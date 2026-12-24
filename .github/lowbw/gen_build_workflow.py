#!/usr/bin/env python3
# Generates .github/workflows/lowbw-build.yml from upstream flutter-build.yml:
# Windows x64, macOS arm64 (Apple silicon) and Ubuntu x64 Flutter builds, unsigned, as artifacts,
# then a lowbw-<version> pre-release on the fork's Releases page with the packages.
# usage: gen_build_workflow.py <flutter-build.yml> <out.yml> [platforms]
#   platforms: comma list of windows,macos,linux (default: all three)
import yaml, sys, copy
src, dst = sys.argv[1], sys.argv[2]
platforms = set((sys.argv[3] if len(sys.argv) > 3 else 'windows,macos,linux').split(','))
# YAML 1.1 reads on/off/yes/no as booleans, which turned the Linux job's matrix key "on"
# (its runner) into "true:" and broke runs-on; only true/false are booleans here, as in GitHub's parser
class Loader(yaml.SafeLoader): pass
Loader.yaml_implicit_resolvers = {k: [r for r in v if r[0] != 'tag:yaml.org,2002:bool']
                                  for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()}
Loader.add_implicit_resolver('tag:yaml.org,2002:bool', __import__('re').compile(r'^(?:true|True|TRUE|false|False|FALSE)$'), list('tTfF'))
d = yaml.load(open(src, encoding='utf-8'), Loader=Loader)
env = d['env']
for k in ['ANDROID_SIGNING_KEY','MACOS_P12_BASE64']: env.pop(k, None)
env.update({'UPLOAD_ARTIFACT':'true','PUBLISH_UPDATE_METADATA':'false','SIGN_BASE_URL':'-2','TAG_NAME':'lowbw'})
drop_names = {'Build pre-built MSI template','Upload unsigned msi template','Upload signed Windows Flutter EXE',
  'Upload signed Windows Flutter MSI','Sign rustdesk self-extracted file','Sign rustdesk files',
  'Verify template payload signatures','Build template packer','Upload unsigned template packer',
  'Verify Windows Flutter version','Patch RustDesk sources for Flutter 3.44 (arm64)' ,
  'Force arm64 Dart SDK + engine','Set SODIUM_LIB_DIR (arm64)',
  # macOS signing / publishing
  'Import the codesign cert','Check sign and import sign key','Import notarize key','Install rcodesign tool',
  'Codesign app and create signed dmg','Upload signed macOS DMG','Test verified updates',
  # linux: arch packages
  'Patch archlinux PKGBUILD','Build archlinux package','Check the archlinux package carries libdrmtap'}
def take(name, keep_arch, keep_names=()):
    j = copy.deepcopy(d['jobs'][name])
    j['strategy']['matrix']['job'] = [x for x in j['strategy']['matrix']['job'] if x['arch'] in keep_arch]
    steps = []
    for s in j['steps']:
        n = s.get('name')
        if n in keep_names: steps.append(s); continue
        if n in drop_names: continue
        if 'action-gh-release' in str(s.get('uses','')): continue
        steps.append(s)
    j['steps'] = steps
    return j
win = take('build-for-windows-flutter', {'x86_64'})
# windows-2022 images no longer ship unzip, which flutter needs; upstream added this step after 1.5.5 (#17560)
if not any('unzip' in (st.get('name') or '') for st in win['steps']):
    i = next(k for k, st in enumerate(win['steps']) if st.get('name') == 'Install flutter')
    win['steps'].insert(i, {'name': 'Ensure unzip is available for Flutter', 'shell': 'bash',
        'run': 'if ! command -v unzip >/dev/null; then\n  choco install unzip --yes --no-progress\n  echo "C:/ProgramData/chocolatey/bin" >> "$GITHUB_PATH"\nfi\n'})
win['steps'].append({'name':'Upload installer and portable exe','uses':'actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a',
    'with':{'name':'rustdesk-lowbw-${{ env.VERSION }}-windows-x64','path':'./SignOutput','if-no-files-found':'error'}})
# macOS arm64 needs the Flutter 3.44 source patch, keep it there
# macOS x86_64 dropped: Lee asked for Apple silicon only (the Intel build failed)
mac = take('build-for-macOS', {'aarch64'}, keep_names={'Patch RustDesk sources for Flutter 3.44 (arm64)'})
# GitHub kept leaving macos-26 jobs unassigned on this fork; macos-15 is Apple silicon too
for x in mac['strategy']['matrix']['job']:
    if str(x.get('os', '')).startswith('macos-26'):
        x['os'] = 'macos-15'
# Xcode ad-hoc signs the app, then build.py copies `service` into Contents/MacOS, which breaks the
# bundle seal: macOS then calls the downloaded app "damaged". So the app is always signed again
# before the dmg: with the Developer ID certificate when the fork has the MACOS_P12_* secrets,
# otherwise ad-hoc as before. With the notary secrets too, the dmg is notarized and stapled, so it
# opens with a double-click. Secrets: MACOS_P12_BASE64, MACOS_P12_PASSWORD,
# MACOS_CODESIGN_IDENTITY ("Developer ID Application: Name (TEAMID)"), MACOS_NOTARY_KEY_ID,
# MACOS_NOTARY_ISSUER_ID, MACOS_NOTARY_KEY_P8_BASE64 (App Store Connect API key).
mac_secrets = {'P12_BASE64': '${{ secrets.MACOS_P12_BASE64 }}', 'P12_PASSWORD': '${{ secrets.MACOS_P12_PASSWORD }}',
               'CODESIGN_IDENTITY': '${{ secrets.MACOS_CODESIGN_IDENTITY }}'}
mac_sign = {'name': 'Sign RustDesk.app (Developer ID if the secrets are set, else ad-hoc)', 'shell': 'bash', 'env': mac_secrets, 'run':
    'set -euo pipefail\n'
    'APP=./flutter/build/macos/Build/Products/Release/RustDesk.app\n'
    'ENT=./flutter/macos/Runner/Release.entitlements\n'
    'if [ -n "$P12_BASE64" ] && [ -n "$P12_PASSWORD" ] && [ -n "$CODESIGN_IDENTITY" ]; then\n'
    '  KEYCHAIN="$RUNNER_TEMP/lowbw-signing.keychain-db"\n'
    '  KC_PASS="$(openssl rand -hex 24)"\n'
    '  security create-keychain -p "$KC_PASS" "$KEYCHAIN"\n'
    '  security set-keychain-settings -lut 21600 "$KEYCHAIN"\n'
    '  security unlock-keychain -p "$KC_PASS" "$KEYCHAIN"\n'
    '  printf "%s" "$P12_BASE64" | base64 --decode > "$RUNNER_TEMP/cert.p12"\n'
    '  security import "$RUNNER_TEMP/cert.p12" -k "$KEYCHAIN" -P "$P12_PASSWORD" -T /usr/bin/codesign\n'
    '  rm -f "$RUNNER_TEMP/cert.p12"\n'
    '  security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k "$KC_PASS" "$KEYCHAIN" >/dev/null\n'
    '  security list-keychains -d user -s "$KEYCHAIN" $(security list-keychains -d user | tr -d \'"\')\n'
    '  security find-identity -v -p codesigning "$KEYCHAIN"\n'
    '  IDENTITY="$CODESIGN_IDENTITY"\n'
    '  echo "MAC_SIGNED=1" >> "$GITHUB_ENV"\n'
    'else\n'
    '  echo "::notice::MACOS_P12_BASE64 / MACOS_P12_PASSWORD / MACOS_CODESIGN_IDENTITY not set, signing ad-hoc (users have to allow the app in Privacy & Security)"\n'
    '  IDENTITY=-\n'
    'fi\n'
    'if [ -f ./.github/scripts/sign-macos-app.sh ]; then\n'
    '  bash ./.github/scripts/sign-macos-app.sh "$APP" "$IDENTITY" "$ENT"\n'
    'else\n'
    '  ts=; [ "$IDENTITY" = - ] || ts=--timestamp\n'
    '  codesign --force --deep --options runtime $ts --sign "$IDENTITY" --entitlements "$ENT" "$APP"\n'
    '  codesign --verify --deep --strict --verbose=2 "$APP"\n'
    'fi\n'}
i = next(k for k, st in enumerate(mac['steps']) if st.get('name') == 'create unsigned dmg')
mac['steps'].insert(i, mac_sign)
mac_notarize = {'name': 'Sign, notarize and staple the dmg (when the secrets are set)', 'shell': 'bash',
  'if': "env.UPLOAD_ARTIFACT == 'true'",
  'env': {'CODESIGN_IDENTITY': '${{ secrets.MACOS_CODESIGN_IDENTITY }}', 'NOTARY_KEY_ID': '${{ secrets.MACOS_NOTARY_KEY_ID }}',
          'NOTARY_ISSUER_ID': '${{ secrets.MACOS_NOTARY_ISSUER_ID }}', 'NOTARY_KEY_P8_BASE64': '${{ secrets.MACOS_NOTARY_KEY_P8_BASE64 }}'},
  'run':
    'set -euo pipefail\n'
    'DMG="rustdesk-${{ env.VERSION }}-${{ matrix.job.arch }}.dmg"\n'
    'if [ "${MAC_SIGNED:-0}" != 1 ]; then echo "ad-hoc build, dmg left as is"; exit 0; fi\n'
    'codesign --force --timestamp --sign "$CODESIGN_IDENTITY" "$DMG"\n'
    'if [ -z "$NOTARY_KEY_ID" ] || [ -z "$NOTARY_ISSUER_ID" ] || [ -z "$NOTARY_KEY_P8_BASE64" ]; then\n'
    '  echo "::warning::MACOS_NOTARY_KEY_ID / MACOS_NOTARY_ISSUER_ID / MACOS_NOTARY_KEY_P8_BASE64 not set: the dmg is signed but not notarized, so macOS still asks users to allow it"\n'
    '  exit 0\n'
    'fi\n'
    'KEY="$RUNNER_TEMP/AuthKey_$NOTARY_KEY_ID.p8"\n'
    'printf "%s" "$NOTARY_KEY_P8_BASE64" | base64 --decode > "$KEY"\n'
    'xcrun notarytool submit "$DMG" --key "$KEY" --key-id "$NOTARY_KEY_ID" --issuer "$NOTARY_ISSUER_ID" --wait --timeout 60m | tee notary.log\n'
    'rm -f "$KEY"\n'
    'grep -q "status: Accepted" notary.log || { echo "::error::notarization was not accepted, see the log above (xcrun notarytool log <id> shows why)"; exit 1; }\n'
    'xcrun stapler staple "$DMG"\n'
    'xcrun stapler validate "$DMG"\n'
    'spctl --assess --type open --context context:primary-signature --verbose=2 "$DMG"\n'
    'echo "MAC_NOTARIZED=1" >> "$GITHUB_ENV"\n'}
i = next(k for k, st in enumerate(mac['steps']) if st.get('name') == 'create unsigned dmg')
mac['steps'].insert(i + 1, mac_notarize)
mac['outputs'] = {'notarized': '${{ steps.mac_flag.outputs.notarized }}'}
i = next(k for k, st in enumerate(mac['steps']) if st.get('name') == mac_notarize['name'])
mac['steps'].insert(i + 1, {'name': 'Record whether the dmg is notarized', 'id': 'mac_flag', 'shell': 'bash',
  'run': 'echo "notarized=${MAC_NOTARIZED:-0}" >> "$GITHUB_OUTPUT"\n'})
lin = take('build-rustdesk-linux', {'x86_64'})
jobs = {
 'generate-bridge': {'uses':'./.github/workflows/bridge.yml','with':{'use-cache':True}},
 'build-RustDeskTempTopMostWindow': {'uses':'./.github/workflows/third-party-RustDeskTempTopMostWindow.yml',
     'with':{'upload-artifact':True,'target':'windows-2022','configuration':'Release','platform':'x64','target_version':'Windows10'}},
 'build-for-windows-flutter': win, 'build-for-macOS': mac, 'build-rustdesk-linux': lin}
# Publish the packages as a pre-release on this fork's Releases page, tag lowbw-<version>.
# Only branches named ...-<version> publish; the tag has a "lowbw-" prefix so upstream's
# tag-triggered workflows (flutter-tag.yml, fdroid.yml: [v]x.y.z[-n]) never fire, and tags made
# with the workflow token start no workflow anyway. A rebuild replaces the release and its tag.
RELEASE_NOTES = """## RustDesk 低带宽版 $VERSION

基于官方 RustDesk $VERSION，加入：逐帧确认和帧窗口流控（按实测到达速率限码率）、libaom 低码率模式、灰度画面。
灰度开关在会话窗口的"显示"菜单里："灰度画面（省带宽）"。主控和被控两端都要装这个版本。
$SIGN_CN

$MAC_CN
### Windows
SmartScreen 拦截时点"更多信息 → 仍要运行"。

### Ubuntu
    sudo apt install ./rustdesk-$VERSION-x86_64.deb

---

## RustDesk low-bandwidth build $VERSION

Official RustDesk $VERSION plus per-frame acks with a frame window (bitrate capped by the measured delivery rate), a libaom low-bitrate mode, and a grayscale option (Display menu in the session window, "灰度画面（省带宽）"). Install it on both sides. $SIGN_EN

$MAC_EN
**Windows:** if SmartScreen blocks it, click "More info → Run anyway".
"""
MAC_CN_UNSIGNED = """### macOS（Apple 芯片）第一次打不开怎么办
1. 打开 dmg，把 RustDesk 拖进"应用程序"。
2. 双击打开 RustDesk，被拦时点"完成"。
3. 打开"系统设置 → 隐私与安全性"，拉到最下面，在 RustDesk 那一行点"仍要打开"，再输入开机密码确认。以后就能正常打开。

如果提示"已损坏，无法打开"，打开"终端"，粘贴下面这行并回车，然后重新打开：

    xattr -cr /Applications/RustDesk.app
"""
MAC_EN_UNSIGNED = """**macOS (Apple silicon), first launch:** drag RustDesk to Applications and open it. When macOS blocks it, go to System Settings → Privacy & Security, scroll down, click "Open Anyway" next to RustDesk and confirm. If macOS says the app is damaged, run `xattr -cr /Applications/RustDesk.app` in Terminal and open it again.
"""
if 'windows' not in platforms:
    del jobs['build-for-windows-flutter'], jobs['build-RustDeskTempTopMostWindow']
if 'macos' not in platforms: del jobs['build-for-macOS']
if 'linux' not in platforms: del jobs['build-rustdesk-linux']
build_jobs = [k for k in ('build-for-windows-flutter', 'build-for-macOS', 'build-rustdesk-linux') if k in jobs]
jobs['publish-release'] = {
 'name': 'Publish pre-release on this fork', 'needs': build_jobs,
 'if': "${{ !cancelled() && contains(needs.*.result, 'success') }}",
 'runs-on': 'ubuntu-latest', 'permissions': {'contents': 'write'},
 'steps': [
  {'name': 'Download packages', 'uses': 'actions/download-artifact@3e5f45b2cfb9172054b4087a40e8e0b5a5461e7c',
   'with': {'pattern': 'rustdesk-*', 'path': 'dist'}},
  {'name': 'Publish lowbw-<version> pre-release', 'shell': 'bash',
   'env': {'GH_TOKEN': '${{ github.token }}', 'GH_REPO': '${{ github.repository }}', 'NOTES': RELEASE_NOTES,
          'MAC_CN_UNSIGNED': MAC_CN_UNSIGNED, 'MAC_EN_UNSIGNED': MAC_EN_UNSIGNED,
          'MAC_NOTARIZED': "${{ needs.build-for-macOS.outputs.notarized || '0' }}" if 'build-for-macOS' in jobs else '0'},
   'run': ('set -euo pipefail\n'
     'case "$GITHUB_REF_NAME" in\n'
     '  *-"$VERSION") ;;\n'
     '  *) echo "::notice::$GITHUB_REF_NAME does not end in -$VERSION, so nothing is published"; exit 0 ;;\n'
     'esac\n'
     'tag="lowbw-$VERSION"\n'
     "mapfile -t files < <(find dist -type f \\( -name '*.dmg' -o -name '*.deb' -o -name '*.exe' -o -name '*.msi' \\) | sort)\n"
     '[ ${#files[@]} -gt 0 ] || { echo "::error::no packages were built"; exit 1; }\n'
     'printf "%s\\n" "${files[@]}"\n'
     'python3 - <<\'PY\' > notes.md\n'
     'import os\n'
     'e = os.environ\n'
     'if e.get("MAC_NOTARIZED") == "1":\n'
     '    sign_cn = "macOS 包已用 Developer ID 签名并经苹果公证，双击即可打开；Windows 和 Ubuntu 包未签名，仅供测试。"\n'
     '    sign_en = "The macOS package is signed with a Developer ID and notarized by Apple; the Windows and Ubuntu packages are unsigned test builds."\n'
     '    mac_cn = "### macOS（Apple 芯片）\\n打开 dmg，把 RustDesk 拖进\\u201c应用程序\\u201d，双击打开即可。\\n"\n'
     '    mac_en = "**macOS (Apple silicon):** open the dmg, drag RustDesk to Applications and open it.\\n"\n'
     'else:\n'
     '    sign_cn, sign_en = "这些安装包没有签名，仅供测试。", "Unsigned test builds."\n'
     '    mac_cn, mac_en = e["MAC_CN_UNSIGNED"], e["MAC_EN_UNSIGNED"]\n'
     'mac_cn, mac_en = mac_cn.rstrip("\\n") + "\\n", mac_en.rstrip("\\n") + "\\n"\n'
     'n = e["NOTES"].replace("$SIGN_CN", sign_cn).replace("$SIGN_EN", sign_en)\n'
     'n = n.replace("$MAC_CN", mac_cn).replace("$MAC_EN", mac_en).replace("$VERSION", e["VERSION"])\n'
     'print(n, end="")\n'
     'PY\n'
     'if gh release view "$tag" >/dev/null 2>&1; then gh release delete "$tag" --cleanup-tag --yes; fi\n'
     'gh release create "$tag" --target "$GITHUB_SHA" --prerelease \\\n'
     '  --title "RustDesk $VERSION 低带宽版 (lowbw)" --notes-file notes.md "${files[@]}"\n'
     'echo "Published $tag: $GITHUB_SERVER_URL/$GITHUB_REPOSITORY/releases/tag/$tag" >> "$GITHUB_STEP_SUMMARY"\n')}]}
out = {'name':'Low-bandwidth build (Windows x64, macOS arm64, Ubuntu; Flutter UI, unsigned)',
 'on': {'push': {'branches': ['lowbw-*']}, 'workflow_dispatch': None},
 'concurrency': {'group':'lowbw-${{ github.ref }}','cancel-in-progress': True},
 'permissions': {'contents':'read'}, 'env': env, 'jobs': jobs}
txt = yaml.safe_dump(out, sort_keys=False, allow_unicode=True, width=200)
txt = txt.replace('inputs.upload-artifact', 'true').replace('inputs.publish-update-metadata', 'false')
hdr = ("# Builds this branch for Windows x64, macOS arm64 (Apple silicon) and Ubuntu x64, unsigned,\n"
       "# as Actions artifacts. Runs on push to the lowbw branches (a workflow_dispatch-only file on a\n"
       "# non-default branch never shows in the Actions tab). Generated from flutter-build.yml.\n")
open(dst,'w',encoding='utf-8').write(hdr+txt)
boolkeys = [l for l in txt.splitlines() if l.strip().startswith(('true:', 'false:'))]
if boolkeys:
    sys.exit('boolean keys in output:\n' + '\n'.join(boolkeys))
leftover = [l for l in txt.split('jobs:', 1)[1].splitlines() if '${{' in l and 'inputs.' in l]
if leftover:
    sys.exit('inputs.* still used after substitution:\n' + '\n'.join(leftover))
for k, v in jobs.items():
    if 'steps' in v: print(k, len(v['steps']), 'steps')
