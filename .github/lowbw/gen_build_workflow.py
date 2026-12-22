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
# Xcode ad-hoc signs the app, then build.py copies `service` into Contents/MacOS, which breaks the
# bundle seal: macOS then calls the downloaded app "damaged". Re-sign ad-hoc before the dmg is made.
mac_sign = {'name': 'Ad-hoc sign RustDesk.app (unsigned build)', 'run':
    'APP=./flutter/build/macos/Build/Products/Release/RustDesk.app\n'
    'if [ -f ./.github/scripts/sign-macos-app.sh ]; then\n'
    '  bash ./.github/scripts/sign-macos-app.sh "$APP" - ./flutter/macos/Runner/Release.entitlements\n'
    'else\n'
    '  codesign --force --deep --options runtime --sign - --entitlements ./flutter/macos/Runner/Release.entitlements "$APP"\n'
    '  codesign --verify --deep --strict --verbose=2 "$APP"\n'
    'fi\n'}
i = next(k for k, st in enumerate(mac['steps']) if st.get('name') == 'create unsigned dmg')
mac['steps'].insert(i, mac_sign)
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
这些安装包没有签名，仅供测试。

### macOS（Apple 芯片）第一次打不开怎么办
1. 打开 dmg，把 RustDesk 拖进"应用程序"。
2. 双击打开 RustDesk，被拦时点"完成"。
3. 打开"系统设置 → 隐私与安全性"，拉到最下面，在 RustDesk 那一行点"仍要打开"，再输入开机密码确认。以后就能正常打开。

如果提示"已损坏，无法打开"，打开"终端"，粘贴下面这行并回车，然后重新打开：

    xattr -cr /Applications/RustDesk.app

### Windows
SmartScreen 拦截时点"更多信息 → 仍要运行"。

### Ubuntu
    sudo apt install ./rustdesk-$VERSION-x86_64.deb

---

## RustDesk low-bandwidth build $VERSION

Official RustDesk $VERSION plus per-frame acks with a frame window (bitrate capped by the measured delivery rate), a libaom low-bitrate mode, and a grayscale option (Display menu in the session window, "灰度画面（省带宽）"). Install it on both sides. Unsigned test builds.

**macOS (Apple silicon), first launch:** drag RustDesk to Applications and open it. When macOS blocks it, go to System Settings → Privacy & Security, scroll down, click "Open Anyway" next to RustDesk and confirm. If macOS says the app is damaged, run `xattr -cr /Applications/RustDesk.app` in Terminal and open it again.

**Windows:** if SmartScreen blocks it, click "More info → Run anyway".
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
   'env': {'GH_TOKEN': '${{ github.token }}', 'GH_REPO': '${{ github.repository }}', 'NOTES': RELEASE_NOTES},
   'run': ('set -euo pipefail\n'
     'case "$GITHUB_REF_NAME" in\n'
     '  *-"$VERSION") ;;\n'
     '  *) echo "::notice::$GITHUB_REF_NAME does not end in -$VERSION, so nothing is published"; exit 0 ;;\n'
     'esac\n'
     'tag="lowbw-$VERSION"\n'
     "mapfile -t files < <(find dist -type f \\( -name '*.dmg' -o -name '*.deb' -o -name '*.exe' -o -name '*.msi' \\) | sort)\n"
     '[ ${#files[@]} -gt 0 ] || { echo "::error::no packages were built"; exit 1; }\n'
     'printf "%s\\n" "${files[@]}"\n'
     'printf "%s" "$NOTES" | sed "s/\\$VERSION/$VERSION/g" > notes.md\n'
     'if gh release view "$tag" >/dev/null 2>&1; then gh release delete "$tag" --cleanup-tag --yes; fi\n'
     'gh release create "$tag" --target "$GITHUB_SHA" --prerelease \\\n'
     '  --title "RustDesk $VERSION 低带宽版 (lowbw, unsigned)" --notes-file notes.md "${files[@]}"\n'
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
