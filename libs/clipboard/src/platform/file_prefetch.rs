//! Low-bandwidth build: read-ahead for files pasted through the clipboard.
//!
//! On the pasting side, the system reads a pasted remote file piece by piece (Explorer through an
//! `IStream` on Windows, the paste task feeding Finder on macOS, the FUSE mount on Linux), and
//! every read becomes one `FileContentsRequest` that waits for its `FileContentsResponse` before
//! the next one is sent. On a slow, high-latency link that stop-and-wait pattern caps the copy at
//! one chunk per round trip, which is why pasting files was much slower than the file transfer
//! window, which keeps several blocks in flight.
//!
//! This module sits between the local reader and the connection. When a file is read
//! sequentially, it asks the peer for the following ranges ahead of time (with stream ids of its
//! own, which the reader never sees) and answers the later reads from what has already arrived.
//! The amount kept in flight follows the measured delivery rate, about twice the
//! bandwidth-delay product, so the copy fills the link without queueing seconds of data in front
//! of the video and input on a slow connection.
//!
//! The peer needs no change: the read-ahead requests are ordinary range requests. Anything the
//! module does not recognise (a seek, a different chunk pattern, an error) falls back to the
//! original one-request-per-read behaviour. Readers must use stream ids below
//! `PREFETCH_STREAM_BASE` for their own requests.

use crate::{send_data, ClipboardFile};
use hbb_common::log;
use parking_lot::Mutex;
use std::{
    collections::{BTreeMap, HashMap},
    time::Instant,
};

/// Set to false to get the original stop-and-wait behaviour back.
pub const LOWBW_CLIPBOARD_FILE_READ_AHEAD: bool = true;

const FILECONTENTS_SIZE: i32 = 0x1;
const FILECONTENTS_RANGE: i32 = 0x2;
const CB_RESPONSE_OK: i32 = 0x1;

/// Size of one read-ahead request.
const CHUNK: u64 = 64 * 1024;
/// Read-ahead kept in flight before any rate is measured.
const INITIAL_WINDOW: u64 = 4 * CHUNK;
const MIN_WINDOW: u64 = 2 * CHUNK;
const MAX_WINDOW: u64 = 16 * 1024 * 1024;
/// Files tracked at the same time (Explorer copies one file at a time; a few spare entries cover
/// interleaved reads).
const MAX_ENTRIES: usize = 4;
/// Stream ids used for read-ahead requests. The C code numbers its own streams from 1 upwards.
pub const PREFETCH_STREAM_BASE: i32 = 0x4000_0000;

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
struct FileKey {
    conn_id: i32,
    have_clip_data_id: bool,
    clip_data_id: i32,
    list_index: i32,
}

enum Chunk {
    InFlight { stream_id: i32, sent: Instant },
    Ready(Vec<u8>),
}

struct Waiting {
    stream_id: i32,
    offset: u64,
    len: u64,
}

struct FileEntry {
    size: Option<u64>,
    /// Chunks keyed by start offset, contiguous from `start` to `next`.
    chunks: BTreeMap<u64, (u64, Chunk)>,
    start: u64,
    next: u64,
    /// End of file seen in a short read-ahead response.
    eof: Option<u64>,
    waiting: Option<Waiting>,
    /// Size of Explorer's last read; the read-ahead always covers at least the next two.
    read_len: u64,
    last_used: Instant,
}

impl FileEntry {
    fn new() -> Self {
        Self {
            size: None,
            chunks: BTreeMap::new(),
            start: 0,
            next: 0,
            eof: None,
            waiting: None,
            read_len: 0,
            last_used: Instant::now(),
        }
    }

    fn end(&self) -> Option<u64> {
        match (self.size, self.eof) {
            (Some(a), Some(b)) => Some(a.min(b)),
            (a, b) => a.or(b),
        }
    }

    fn reset(&mut self, from: u64) {
        self.chunks.clear();
        self.start = from;
        self.next = from;
        self.eof = None;
        self.waiting = None;
    }

    /// Returns the requested bytes if the whole range is ready, `Some(None)` if it is covered but
    /// some of it is still on the way, and `None` if the read-ahead does not cover it.
    fn try_take(&mut self, offset: u64, len: u64) -> Option<Option<Vec<u8>>> {
        let end = match self.end() {
            Some(e) => (offset + len).min(e),
            None => offset + len,
        };
        if offset < self.start || end > self.next || offset > end {
            return None;
        }
        let mut pending = false;
        for (&cstart, (clen, chunk)) in self.chunks.iter() {
            let cend = cstart + *clen;
            if cend <= offset || cstart >= end {
                continue;
            }
            if let Chunk::InFlight { .. } = chunk {
                pending = true;
            }
        }
        if pending {
            return Some(None);
        }
        let mut out = Vec::with_capacity((end - offset) as usize);
        for (&cstart, (clen, chunk)) in self.chunks.iter() {
            let cend = cstart + *clen;
            if cend <= offset || cstart >= end {
                continue;
            }
            if let Chunk::Ready(data) = chunk {
                let from = offset.max(cstart) - cstart;
                let to = (end.min(cend) - cstart).min(data.len() as u64);
                if from < to {
                    out.extend_from_slice(&data[from as usize..to as usize]);
                }
            }
        }
        // Drop what Explorer has now read, keeping a partly read chunk.
        let consumed: Vec<u64> = self
            .chunks
            .iter()
            .filter(|(&cstart, (clen, _))| cstart + *clen <= end)
            .map(|(&cstart, _)| cstart)
            .collect();
        for c in consumed {
            self.chunks.remove(&c);
        }
        self.start = self
            .chunks
            .keys()
            .next()
            .copied()
            .unwrap_or(end.max(self.start));
        if self.chunks.is_empty() {
            self.start = end;
            if self.next < end {
                self.next = end;
            }
        }
        Some(Some(out))
    }

    fn ahead_bytes(&self) -> u64 {
        self.chunks.values().map(|(len, _)| *len).sum()
    }
}

struct RateMeter {
    base_rtt_ms: Option<u64>,
    window_start: Instant,
    window_bytes: u64,
    rate: Option<f64>, // bytes per second
}

impl RateMeter {
    fn new() -> Self {
        Self {
            base_rtt_ms: None,
            window_start: Instant::now(),
            window_bytes: 0,
            rate: None,
        }
    }

    fn on_arrival(&mut self, bytes: u64, latency_ms: u64) {
        self.base_rtt_ms = Some(match self.base_rtt_ms {
            Some(b) => b.min(latency_ms.max(1)),
            None => latency_ms.max(1),
        });
        self.window_bytes += bytes;
        let elapsed = self.window_start.elapsed().as_secs_f64();
        if elapsed >= 0.5 {
            let sample = self.window_bytes as f64 / elapsed;
            self.rate = Some(match self.rate {
                Some(r) => r * 0.5 + sample * 0.5,
                None => sample,
            });
            self.window_start = Instant::now();
            self.window_bytes = 0;
        }
    }

    fn window(&self) -> u64 {
        match (self.rate, self.base_rtt_ms) {
            (Some(rate), Some(rtt)) => {
                let bdp = rate * rtt as f64 / 1000.0;
                ((bdp * 2.0) as u64 + CHUNK).clamp(MIN_WINDOW, MAX_WINDOW)
            }
            _ => INITIAL_WINDOW,
        }
    }
}

struct ConnState {
    meter: RateMeter,
}

#[derive(Default)]
struct State {
    files: HashMap<FileKey, FileEntry>,
    /// Read-ahead stream id -> (file, chunk start).
    prefetch: HashMap<i32, (FileKey, u64)>,
    /// Pending size requests: (conn, stream id) -> file.
    size_requests: HashMap<(i32, i32), FileKey>,
    conns: HashMap<i32, ConnState>,
    next_stream_id: i32,
}

lazy_static::lazy_static! {
    static ref STATE: Mutex<State> = Mutex::new(State::default());
}

/// What `client_file_contents_request` should do with a request from Explorer.
pub enum OutgoingAction {
    /// Send it to the peer as before.
    Send,
    /// Answer Explorer now with these bytes.
    Answer(Vec<u8>),
    /// The bytes are already on the way; the answer comes with the incoming response.
    Wait,
}

/// A response for the C code.
pub struct Delivery {
    pub msg_flags: i32,
    pub stream_id: i32,
    pub data: Vec<u8>,
}

fn alloc_stream_id(state: &mut State) -> i32 {
    if state.next_stream_id < PREFETCH_STREAM_BASE || state.next_stream_id == i32::MAX {
        state.next_stream_id = PREFETCH_STREAM_BASE;
    }
    let id = state.next_stream_id;
    state.next_stream_id += 1;
    id
}

fn evict(state: &mut State, keep: FileKey) {
    while state.files.len() > MAX_ENTRIES {
        let oldest = state
            .files
            .iter()
            .filter(|(k, _)| **k != keep)
            .min_by_key(|(_, e)| e.last_used)
            .map(|(k, _)| *k);
        match oldest {
            Some(k) => {
                state.files.remove(&k);
                state.prefetch.retain(|_, (fk, _)| *fk != k);
            }
            None => break,
        }
    }
}

/// Sends read-ahead requests until the file's window is full.
fn top_up(state: &mut State, key: FileKey) {
    let rate_window = state
        .conns
        .get(&key.conn_id)
        .map(|c| c.meter.window())
        .unwrap_or(INITIAL_WINDOW);
    let read_len = state.files.get(&key).map(|e| e.read_len).unwrap_or(0);
    let window = rate_window
        .max(read_len.saturating_mul(2))
        .min(MAX_WINDOW.max(read_len * 2));
    let mut to_send = Vec::new();
    loop {
        let Some(entry) = state.files.get(&key) else {
            return;
        };
        if entry.ahead_bytes() + CHUNK > window.max(CHUNK) {
            break;
        }
        let offset = entry.next;
        let len = match entry.end() {
            Some(end) if offset >= end => break,
            Some(end) => CHUNK.min(end - offset),
            None => CHUNK,
        };
        let stream_id = alloc_stream_id(state);
        let entry = state.files.get_mut(&key).unwrap();
        entry.chunks.insert(
            offset,
            (
                len,
                Chunk::InFlight {
                    stream_id,
                    sent: Instant::now(),
                },
            ),
        );
        entry.next = offset + len;
        state.prefetch.insert(stream_id, (key, offset));
        to_send.push((stream_id, offset, len));
    }
    for (stream_id, offset, len) in to_send {
        let req = ClipboardFile::FileContentsRequest {
            stream_id,
            list_index: key.list_index,
            dw_flags: FILECONTENTS_RANGE,
            n_position_low: (offset & 0xFFFF_FFFF) as u32 as i32,
            n_position_high: (offset >> 32) as u32 as i32,
            cb_requested: len as u32 as i32,
            have_clip_data_id: key.have_clip_data_id,
            clip_data_id: key.clip_data_id,
        };
        if let Err(e) = send_data(key.conn_id, req) {
            log::warn!("clipboard read-ahead: failed to send request: {:?}", e);
            // Forget the chunk so a later read asks for it again.
            if let Some(entry) = state.files.get_mut(&key) {
                entry.reset(offset);
            }
            state.prefetch.remove(&stream_id);
            break;
        }
    }
}

/// Called with every file contents request the local C code is about to send.
pub fn on_outgoing_request(conn_id: i32, req: &ClipboardFile) -> OutgoingAction {
    if !LOWBW_CLIPBOARD_FILE_READ_AHEAD {
        return OutgoingAction::Send;
    }
    let ClipboardFile::FileContentsRequest {
        stream_id,
        list_index,
        dw_flags,
        n_position_low,
        n_position_high,
        cb_requested,
        have_clip_data_id,
        clip_data_id,
    } = req
    else {
        return OutgoingAction::Send;
    };
    let key = FileKey {
        conn_id,
        have_clip_data_id: *have_clip_data_id,
        clip_data_id: *clip_data_id,
        list_index: *list_index,
    };
    let mut state = STATE.lock();
    state.conns.entry(conn_id).or_insert_with(|| ConnState {
        meter: RateMeter::new(),
    });
    if *dw_flags == FILECONTENTS_SIZE {
        state.size_requests.insert((conn_id, *stream_id), key);
        return OutgoingAction::Send;
    }
    if *dw_flags != FILECONTENTS_RANGE {
        return OutgoingAction::Send;
    }
    let offset = (*n_position_high as u32 as u64) << 32 | *n_position_low as u32 as u64;
    let len = *cb_requested as u32 as u64;
    if len == 0 {
        return OutgoingAction::Send;
    }
    if !state.files.contains_key(&key) {
        state.files.insert(key, FileEntry::new());
        evict(&mut state, key);
    }
    let entry = state.files.get_mut(&key).unwrap();
    entry.last_used = Instant::now();
    entry.read_len = len;
    let action = match entry.try_take(offset, len) {
        Some(Some(data)) => OutgoingAction::Answer(data),
        Some(None) => {
            entry.waiting = Some(Waiting {
                stream_id: *stream_id,
                offset,
                len,
            });
            OutgoingAction::Wait
        }
        None => {
            // Not covered: a first read or a seek. Send it as before and read ahead after it.
            let old: Vec<i32> = entry
                .chunks
                .values()
                .filter_map(|(_, c)| match c {
                    Chunk::InFlight { stream_id, .. } => Some(*stream_id),
                    _ => None,
                })
                .collect();
            entry.reset(offset + len);
            for id in old {
                state.prefetch.remove(&id);
            }
            OutgoingAction::Send
        }
    };
    top_up(&mut state, key);
    action
}

/// Called with every file contents response from the peer. Returns the responses to hand to the
/// C code (none when the response was a read-ahead nobody is waiting for yet).
pub fn on_incoming_response(
    conn_id: i32,
    msg_flags: i32,
    stream_id: i32,
    data: Vec<u8>,
) -> Vec<Delivery> {
    if !LOWBW_CLIPBOARD_FILE_READ_AHEAD {
        return vec![Delivery {
            msg_flags,
            stream_id,
            data,
        }];
    }
    let mut state = STATE.lock();
    if stream_id < PREFETCH_STREAM_BASE {
        if let Some(key) = state.size_requests.remove(&(conn_id, stream_id)) {
            if msg_flags == CB_RESPONSE_OK && data.len() >= 8 {
                let mut b = [0u8; 8];
                b.copy_from_slice(&data[..8]);
                let size = u64::from_le_bytes(b);
                let entry = state.files.entry(key).or_insert_with(FileEntry::new);
                entry.size = Some(size);
                entry.last_used = Instant::now();
                evict(&mut state, key);
            }
        }
        return vec![Delivery {
            msg_flags,
            stream_id,
            data,
        }];
    }
    let Some((key, offset)) = state.prefetch.remove(&stream_id) else {
        // A read-ahead for a file or range that has since been dropped.
        return vec![];
    };
    let recv_bytes = data.len() as u64;
    let mut deliveries = Vec::new();
    let mut resend = None;
    let latency_ms;
    {
        let Some(entry) = state.files.get_mut(&key) else {
            return vec![];
        };
        let Some((len, chunk)) = entry.chunks.get_mut(&offset) else {
            return vec![];
        };
        latency_ms = match chunk {
            Chunk::InFlight { sent, .. } => sent.elapsed().as_millis() as u64,
            Chunk::Ready(_) => return vec![],
        };
        if msg_flags != CB_RESPONSE_OK {
            // Give up on read-ahead for this file; a waiting read goes out as a normal request.
            log::warn!("clipboard read-ahead: peer refused a range, falling back");
            let waiting = entry.waiting.take();
            let ids: Vec<i32> = entry
                .chunks
                .values()
                .filter_map(|(_, c)| match c {
                    Chunk::InFlight { stream_id, .. } => Some(*stream_id),
                    _ => None,
                })
                .collect();
            entry.reset(u64::MAX / 2);
            entry.size = Some(0);
            for id in ids {
                state.prefetch.remove(&id);
            }
            if let Some(w) = waiting {
                resend = Some(w);
            }
        } else {
            let got = data.len() as u64;
            let expected = *len;
            if got < expected {
                let eof = offset + got;
                entry.eof = Some(entry.eof.map_or(eof, |e| e.min(eof)));
                *len = got;
            }
            *chunk = Chunk::Ready(data);
            // Answer a read that was waiting for this.
            if let Some(w) = entry.waiting.as_ref() {
                match entry.try_take(w.offset, w.len) {
                    Some(Some(bytes)) => {
                        let w = entry.waiting.take().unwrap();
                        deliveries.push(Delivery {
                            msg_flags: CB_RESPONSE_OK,
                            stream_id: w.stream_id,
                            data: bytes,
                        });
                    }
                    Some(None) => {}
                    None => {
                        // Should not happen; let the read go out on its own.
                        resend = entry.waiting.take();
                    }
                }
            }
        }
    }
    if let Some(c) = state.conns.get_mut(&conn_id) {
        c.meter.on_arrival(recv_bytes, latency_ms);
    }
    if let Some(w) = resend {
        let req = ClipboardFile::FileContentsRequest {
            stream_id: w.stream_id,
            list_index: key.list_index,
            dw_flags: FILECONTENTS_RANGE,
            n_position_low: (w.offset & 0xFFFF_FFFF) as u32 as i32,
            n_position_high: (w.offset >> 32) as u32 as i32,
            cb_requested: w.len as u32 as i32,
            have_clip_data_id: key.have_clip_data_id,
            clip_data_id: key.clip_data_id,
        };
        if let Err(e) = send_data(conn_id, req) {
            log::error!("clipboard read-ahead: failed to resend request: {:?}", e);
        }
    } else {
        top_up(&mut state, key);
    }
    deliveries
}

/// Tells the read-ahead a file's size when the reader already knows it from the file list (macOS
/// and Linux do not send a size request first).
pub fn note_size(conn_id: i32, have_clip_data_id: bool, clip_data_id: i32, list_index: i32, size: u64) {
    if !LOWBW_CLIPBOARD_FILE_READ_AHEAD {
        return;
    }
    let key = FileKey {
        conn_id,
        have_clip_data_id,
        clip_data_id,
        list_index,
    };
    let mut state = STATE.lock();
    state.conns.entry(conn_id).or_insert_with(|| ConnState {
        meter: RateMeter::new(),
    });
    let entry = state.files.entry(key).or_insert_with(FileEntry::new);
    // A size that is already set is kept (Some(0) also marks a file whose read-ahead was given up).
    if entry.size.is_none() {
        entry.size = Some(size);
    }
    entry.last_used = Instant::now();
    evict(&mut state, key);
}

/// Forgets everything about a connection's pasted files (new clipboard, or the clipboard was
/// emptied).
pub fn clear_conn(conn_id: i32) {
    let mut state = STATE.lock();
    state.files.retain(|k, _| k.conn_id != conn_id);
    state.prefetch.retain(|_, (k, _)| k.conn_id != conn_id);
    state.size_requests.retain(|(c, _), _| *c != conn_id);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn take_assembles_across_chunks() {
        let mut e = FileEntry::new();
        e.reset(0);
        e.chunks.insert(0, (4, Chunk::Ready(vec![0, 1, 2, 3])));
        e.chunks.insert(4, (4, Chunk::Ready(vec![4, 5, 6, 7])));
        e.next = 8;
        assert_eq!(e.try_take(2, 4), Some(Some(vec![2, 3, 4, 5])));
        assert_eq!(e.start, 4);
        assert_eq!(e.try_take(6, 2), Some(Some(vec![6, 7])));
        assert!(e.chunks.is_empty());
        assert_eq!(e.try_take(8, 2), None);
    }

    #[test]
    fn take_waits_for_in_flight() {
        let mut e = FileEntry::new();
        e.chunks.insert(
            0,
            (
                4,
                Chunk::InFlight {
                    stream_id: PREFETCH_STREAM_BASE,
                    sent: Instant::now(),
                },
            ),
        );
        e.next = 4;
        assert_eq!(e.try_take(0, 4), Some(None));
    }

    #[test]
    fn take_stops_at_eof() {
        let mut e = FileEntry::new();
        e.chunks.insert(0, (3, Chunk::Ready(vec![9, 9, 9])));
        e.next = 3;
        e.eof = Some(3);
        assert_eq!(e.try_take(0, 64), Some(Some(vec![9, 9, 9])));
    }
}
