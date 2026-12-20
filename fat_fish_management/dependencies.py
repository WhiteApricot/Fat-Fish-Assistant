"""Pinned external acquisition and minimal, hash-checked compatibility patches.

Only this module creates third-party payloads, always outside the source repository.
"""
# Direct workers are also launched by filename, including with Python -I.
if __package__ in (None, ''):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hashlib
from html.parser import HTMLParser
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import time
import tarfile
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

PROJECT=Path(__file__).resolve().parents[1]
DEFAULT_PLUGINS=['astrbot_plugin_continuous_message','meme_manager']
RELEASE_LAYOUT='runtime-tree-v1'

def link_or_copy(source,target):
    try:os.link(source,target)
    except OSError:shutil.copy2(source,target)

def digest(path):
    with Path(path).open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()

def _linux_core():
    """Apply the Ubuntu x86_64 artifact overlay to identical Core package versions."""
    base = load('core.json')
    overlay = json.loads((PROJECT / 'manifests' / 'linux-core-x86_64.json').read_text(encoding='utf-8'))
    snapshot = json.dumps(base, sort_keys=True, separators=(',', ':')).encode()
    if (overlay.get('schema') != 1 or overlay.get('target') != 'linux-x86_64-cp312-glibc2.39'
            or overlay.get('base_sha256') != hashlib.sha256(snapshot).hexdigest()):
        raise ValueError('Linux artifact overlay does not match the pinned Core package versions')
    omitted = set(overlay['omit'])
    if omitted != {'pywin32', 'win32_setctime'}:
        raise ValueError('Unexpected platform-only omissions from Linux Core')
    native = {row['name']: row for row in overlay['replace']}
    required = {row['name'] for row in base if '-win_' in row['file'] and row['name'] not in omitted}
    if set(native) != required or len(native) != len(overlay['replace']):
        raise ValueError('Missing or duplicate Linux native wheel')
    rows = []
    for row in base:
        name = row['name']
        if name in omitted:
            continue
        if name in native:
            wheel = native[name]
            if (wheel['version'] != row['version'] or wheel['format'] != 'wheel'
                    or '-win_' in wheel['file'] or not wheel['file'].endswith('.whl')):
                raise ValueError('Invalid Linux Core replacement for ' + name)
            row = {**row, **wheel}
        rows.append(row)
    return rows


def load(name):
    if name == 'linux-core.json':
        return _linux_core()
    return json.loads((PROJECT / 'manifests' / name).read_text(encoding='utf-8'))

def prune_download_cache(cache,built=()):
    """Evict only known, hash-verified inputs; leave unknown/user files alone."""
    cache=external(cache)
    removed=0
    for manifest in ['core.json','chat.json','build.json','sources.json','assets.json','dashboard.json','python-runtime.json','starter-memes.json']:
        rows=load(manifest);rows=rows.get('files',[rows]) if isinstance(rows,dict) else rows
        for row in rows:
            name=row.get('file',row.get('filename'))
            expected=row.get('archive_sha256',row.get('sha256'))
            if not name or Path(name).name!=name:continue
            for group in ['', 'artifacts','core-wheels','chat-wheels','build-tools','full-extra-wheels']:
                path=cache/group/name
                if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(cache) and digest(path)==expected:
                    removed+=path.stat().st_size;path.unlink()
    for row in built:
        name=row.get('file');expected=row.get('wheel_sha256')
        if not name or Path(name).name!=name or not expected:continue
        for group in ['core-wheels','chat-wheels']:
            path=cache/group/name
            if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(cache) and digest(path)==expected:
                removed+=path.stat().st_size;path.unlink()
    return removed

def acquisition_receipt(cache,name,source,sha256):
    # Only public pinned source URLs enter this log. No business credentials.
    with (cache/'acquisition.jsonl').open('a',encoding='utf-8') as log:
        log.write(json.dumps({'file':name,'source':source,'sha256':sha256,'time':time.time()})+'\n')

def external(path):
    path=Path(path).resolve()
    if path==PROJECT or PROJECT in path.parents:raise ValueError('Third-party payloads must be outside the repository')
    return path

def safe_path(root,name):
    if '\\' in name or ':' in name or PurePosixPath(name).is_absolute() or '..' in PurePosixPath(name).parts:raise ValueError('Unsafe archive path')
    path=(root/name).resolve();path.relative_to(root.resolve());return path

class OfficialReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        destination=urllib.parse.urlsplit(newurl)
        if destination.scheme!='https' or destination.hostname not in {
            'github.com','release-assets.githubusercontent.com','objects.githubusercontent.com',
        } or destination.username or destination.password or destination.port not in {None,443}:
            raise ValueError('Untrusted official Release redirect')
        return super().redirect_request(request,fp,code,message,headers,newurl)


def acquire(spec,cache,offline=False,progress=None,*,official_release=False):
    cache=external(cache);cache.mkdir(parents=True,exist_ok=True)
    name=spec.get('filename',spec.get('file'))
    if not name or Path(name).name!=name:raise ValueError('Invalid cache filename')
    target=cache/name;expected=spec.get('archive_sha256',spec.get('sha256'))
    if not expected or len(expected)!=64:raise ValueError('Missing pinned SHA-256')
    expected_size=spec.get('size')
    if official_release and (not spec.get('url','').startswith('https://github.com/LuckyLilliaDev/LuckyLilliaBot/releases/download/')
                             or type(expected_size) is not int or expected_size<1):
        raise ValueError('Expected a pinned official LLBot Release asset')
    if target.exists():
        if (expected_size is not None and target.stat().st_size!=expected_size) or digest(target)!=expected:raise ValueError('Cached hash mismatch: '+name+'; quarantine it before retry')
        if progress:progress('cache-hit',name)
        acquisition_receipt(cache,name,'verified-cache',expected)
        return target
    if offline:raise FileNotFoundError('Offline cache miss: '+name)
    url=spec.get('url')
    candidates=[]
    if not official_release and spec.get('source','').startswith('https://pypi.org/'):
        # Resolve only the exact locked filename; never let an index choose versions.
        class Links(HTMLParser):
            def handle_starttag(self,tag,attrs):
                href=dict(attrs).get('href','')
                if tag=='a':self.links.append(href)
        index='https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple/'+spec['name'].lower().replace('_','-')+'/'
        try:
            parser=Links();parser.links=[]
            with urllib.request.urlopen(index,timeout=15) as r:parser.feed(r.read().decode('utf-8'))
            for href in parser.links:
                candidate=urllib.parse.urljoin(index,href)
                parsed=urllib.parse.urlparse(candidate)
                if parsed.scheme=='https' and parsed.hostname in {'mirrors.tuna.tsinghua.edu.cn','pypi.tuna.tsinghua.edu.cn'} and urllib.parse.unquote(parsed.path.rsplit('/',1)[-1])==name:
                    candidates.append(candidate)
        except Exception:pass  # Official metadata remains available as fallback.
    if not official_release and url and url.startswith('https://huggingface.co/'):
        candidates.append(url.replace('https://huggingface.co/','https://hf-mirror.com/',1))
    # Custom acceleration is opt-in for FFA dependencies. Official LLBot
    # always uses its original URL, through the user's configured HTTPS proxy if any.
    accelerator=os.environ.get('FFA_GITHUB_TRANSFER_BASE','').rstrip('/')
    if not official_release and accelerator and url:
        source=urllib.parse.urlsplit(url)
        proxy=urllib.parse.urlsplit(accelerator)
        if (source.hostname in {'github.com','codeload.github.com'} and not source.query
                and proxy.scheme=='https' and proxy.hostname and not proxy.username
                and not proxy.password and not proxy.query and not proxy.fragment):
            candidates.append(accelerator+'/'+url)
    if not official_release:
        candidates.extend(spec.get('mirrors',[]))
    # Resolve official PyPI lazily, so a working mirror needs no overseas request.
    candidates.append(url)
    if progress:progress('download',name)
    errors=[]
    opener=urllib.request.build_opener(OfficialReleaseRedirect()) if official_release else None
    attempts=[(candidate,opener) for candidate in dict.fromkeys(candidates)]
    if official_release and urllib.request.getproxies().get('https'):
        attempts.append((url,urllib.request.build_opener(urllib.request.ProxyHandler({}),OfficialReleaseRedirect())))
    for candidate,source_opener in attempts:
        partial=target.with_name(target.name+'.part-'+secrets.token_hex(5))
        try:
            if candidate is None:
                metadata_url=spec['source']
                if urllib.parse.urlparse(metadata_url).hostname!='pypi.org':raise ValueError('Untrusted package resolver')
                with urllib.request.urlopen(metadata_url,timeout=30) as r:metadata=json.load(r)
                row=next((x for x in metadata['urls'] if x['filename']==name and x['digests']['sha256']==expected),None)
                if row is None:raise ValueError('Pinned artifact unavailable')
                candidate=row['url']
            if urllib.parse.urlparse(candidate).scheme!='https':raise ValueError('HTTPS source required')
            request_open=source_opener.open if source_opener else urllib.request.urlopen
            with request_open(candidate,timeout=15 if official_release else 30) as r,partial.open('xb') as out:
                if urllib.parse.urlparse(r.url).scheme!='https':raise ValueError('Insecure redirect refused')
                total=int(getattr(r,'headers',{}).get('Content-Length',0) or 0)
                started=time.monotonic();received=0;last=0
                def notify(done=False):
                    if progress and os.environ.get('FFA_TRANSFER_PROGRESS')=='1':
                        elapsed=max(time.monotonic()-started,.001)
                        eta=round(max(0,total-received)*elapsed/received) if total>0 and received>0 else None
                        progress('transfer',json.dumps({'file':name,'source':urllib.parse.urlparse(candidate).hostname,'bytes':received,'total':total,'eta_seconds':eta,'done':done},ensure_ascii=False))
                notify()
                while True:
                    chunk=r.read(65536)
                    if not chunk:break
                    received+=len(chunk)
                    if expected_size is not None and received>expected_size:raise ValueError('Downloaded size exceeds release lock')
                    if official_release and time.monotonic()-started>180:raise TimeoutError('Release transfer deadline exceeded')
                    out.write(chunk)
                    if time.monotonic()-last>=.25:notify();last=time.monotonic()
                notify(True)
            if (expected_size is not None and received!=expected_size) or digest(partial)!=expected:raise ValueError('Downloaded hash mismatch: '+name)
            partial.replace(target)
            acquisition_receipt(cache,name,candidate,expected)
            break
        except Exception as exc:
            source=urllib.parse.urlsplit(candidate or spec.get('source','')).hostname
            kind=f'HTTP {exc.code}' if isinstance(exc,urllib.error.HTTPError) else type(exc).__name__
            errors.append(f'{source}: {kind}')
        finally:
            partial.unlink(missing_ok=True)
    else:raise RuntimeError('All pinned sources failed: '+name+'; '+','.join(errors))

    return target

def unpack(archive,destination,prefix='',select=None):
    destination=external(destination)
    destination.mkdir(parents=True,exist_ok=False)
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            for item in z.infolist():
                if not item.filename.startswith(prefix):raise ValueError('Archive prefix mismatch')
                name=item.filename[len(prefix):]
                if not name or item.is_dir():continue
                if select is not None and name not in select:continue
                if stat.S_ISLNK(item.external_attr>>16):raise ValueError('Archive symlink refused')
                target=safe_path(destination,name);target.parent.mkdir(parents=True,exist_ok=True)
                with z.open(item) as r,target.open('xb') as out:shutil.copyfileobj(r,out)
    else:
        with tarfile.open(archive) as tar:
            for item in tar.getmembers():
                safe_path(destination,item.name)
                if item.issym() or item.islnk() or item.isdev():raise ValueError('Archive links/devices refused')
            tar.extractall(destination,filter='data')

def apply_patches(target,spec):
    if not spec.get('patches'):return
    patchfile=PROJECT/spec['patches']
    if digest(patchfile)!=spec['patch_sha256']:raise ValueError('Patch manifest hash mismatch')
    for change in json.loads(patchfile.read_text(encoding='utf-8')):
        path=safe_path(target,change['path'])
        if (digest(path) if path.exists() else None)!=change['before']:raise ValueError('Patch precondition mismatch: '+change['path'])
        lines=path.read_bytes().decode('utf-8').splitlines(keepends=True) if path.exists() else []
        last=len(lines)+1
        for edit in reversed(change['edits']):
            a,b=edit['start'],edit['end']
            if not 0<=a<=b<=len(lines) or b>last or lines[a:b]!=edit['old']:raise ValueError('Patch context mismatch')
            lines[a:b]=edit['new'];last=a
        data=''.join(lines).encode('utf-8')
        if hashlib.sha256(data).hexdigest()!=change['after']:raise ValueError('Patch result hash mismatch')
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)

def selected_sources(sources, plugins):
    """Allow explicit opt-in only for reviewed, pinned plugin source entries."""
    names = set(DEFAULT_PLUGINS if plugins is None else plugins)
    optional = names.difference(DEFAULT_PLUGINS)
    for name in optional:
        matches = [entry for entry in sources if entry['name'] == name]
        if (len(matches) != 1 or not name.isascii() or not name.isidentifier()
                or name.lower().startswith('fat_fish_')
                or name.casefold() in {x.casefold() for x in (*DEFAULT_PLUGINS, 'astrbot_plugin_livingmemory')}
                or matches[0].get('target') != 'plugins/' + name
                or matches[0].get('optional_plugin') is not True
                or len(matches[0].get('archive_sha256', '')) != 64):
            raise ValueError('Unknown plugin selection')
    if len({name.casefold() for name in names}) != len(names):
        raise ValueError('Conflicting plugin names')
    names.update(('astrbot', 'selfreply-decision', 'astrbot_plugin_livingmemory'))
    return [entry for entry in sources if entry['name'] in names]


_DEBOUNCE_SCHEMA = (
    '9d06511fa2ae1f0ed64fffa1ad06bb3aa8ea52ad2ba1374960a0493c8e24e962',
    '632e366b9a38150079ffaf2a83c10144cfa52c0e72feabb74bd57135872fd787',
)


def patch_debounce_hint(plugin):
    """Normalize the pinned continuous-message settings on fresh and reused builds."""
    path = plugin / '_conf_schema.json'
    raw = path.read_bytes()
    original, patched = _DEBOUNCE_SCHEMA
    checksum = hashlib.sha256(raw).hexdigest()
    if checksum == patched:
        return
    if checksum != original:
        raise ValueError('Unexpected continuous-message configuration schema')
    hint = json.loads(raw)['debounce']['items']['enable_adaptive_debounce']['hint']
    text = '根据消息长度、结尾标点和连续短句动态调整等待时间，适合不支持输入状态通知的平台。新增消息不会刷新单轮总等待上限。'
    updated = raw.replace(hint.encode('utf-8'), text.encode('utf-8'), 1)
    if hashlib.sha256(updated).hexdigest() != patched:
        raise ValueError('Continuous-message hint patch result mismatch')
    path.write_bytes(updated)


def patch_market_notice(dashboard):
    """Use the pinned dashboard's dismissible operation dialog for FFA decisions."""
    asset = dashboard / "assets/ExtensionPage-D3XSZnUj.js"
    source = asset.read_bytes()
    original = 'g=(e,t)=>{bt.value=e,Je.value=!0,Sa.value=t}'
    updated = (
        'g=(e,t)=>{if(typeof e==="string"&&/^肥鱼助手(?:暂停安装|已阻止安装)：/.test(e)){'
        'const review=e.startsWith("肥鱼助手暂停安装：");'
        'Je.value=!1;N.title=review?"等待 DeepSeek Harness 审核":"插件安装已阻止";'
        'N.show=!0;Se(review?3:2,e,-1);return}bt.value=e,Je.value=!0,Sa.value=t}'
    )
    # A pending timer from another completed operation must not dismiss a review.
    edits = [(original, updated),
             ("l!==-1&&setTimeout(Yt,l)", "l!==-1&&setTimeout(()=>{N.result===t&&N.statusCode===e&&Yt()},l)")]
    for prop, value in [("color", "warning"), ("icon", "mdi-shield-alert-outline")]:
        prefix = prop + ":a(ue).statusCode===1?"
        edits.append((prefix, prop + ':a(ue).statusCode===3?"' + value + '":a(ue).statusCode===1?'))
    # Keep native success, refresh and readme handling. The notice also works
    # when upgrading from the earlier dashboard without success warnings.
    old_success = "ra({name:e.data.name,repo:e.data.repo||null}),await ct()},Vl="
    prior_success = old_success.replace("await ct()", 'await ct(),e.data.ffa_notice&&(Je.value=!1,N.title="已安装，请留意",N.show=!0,Se(3,e.data.ffa_notice,15000))')
    new_success = prior_success.replace("ffa_notice,15000", "ffa_notice,-1")
    base_edits = len(edits)
    edits.extend([
        (old_success, new_success),
        ('ao={class:"text-h4 font-weight-bold"}',
         'ao={class:"text-body-1",style:{"white-space":"pre-wrap","overflow-wrap":"anywhere","max-height":"42vh","overflow-y":"auto"}}'),
        ('Object.assign(A,n.data),Se(1,n.data.message),setTimeout',
         'Object.assign(A,n.data),n.data.data?.ffa_notice?(N.title="已更新，请留意",Se(3,n.data.data.ffa_notice,-1)):Se(1,n.data.message),setTimeout'),
        ('if(L.length===0)Se(1,i("messages.updateAllSuccess"));else{',
         'const notices=(v.data.data?.results||[]).filter(x=>x.status==="ok"&&x.ffa_notice)'
         '.map(x=>x.name+"\\n"+x.ffa_notice).join("\\n\\n");'
         'if(L.length===0)notices?(N.title="批量更新完成，请留意",Se(3,notices,-1)):Se(1,i("messages.updateAllSuccess"));else{'),
        ('Se(2,`${q}\n${ne}`,-1)', 'Se(2,`${q}\n${ne}`+(notices?"\\n\\n已更新的插件还有以下变化\\n"+notices:""),-1)'),
    ])
    # Previous sealed releases are accepted only as complete, known variants.
    previous = updated.replace("肥鱼助手", "FFA ").replace("DeepSeek Harness", "DSH")
    raw = source.replace(previous.encode(), updated.encode()).replace(prior_success.encode(), old_success.encode())
    for old, new in reversed(edits):
        raw = raw.replace(new.encode(), old.encode())
    if hashlib.sha256(raw).hexdigest() != "8638b7064938f92fe21f8b1d55166c79ec82a6dae9e26e4ce2c2208816cdb2ef":
        raise ValueError("Unrecognized AstrBot extension page")
    result = raw
    for index, (old, new) in enumerate(edits):
        if index == base_edits:
            prior = result
        if result.count(old.encode()) != 1:
            raise ValueError("Unexpected dashboard notice selector")
        result = result.replace(old.encode(), new.encode())
    if source == result:
        return
    if source not in (raw, prior, prior.replace(updated.encode(), previous.encode()),
                      prior.replace(old_success.encode(), prior_success.encode())):
        raise ValueError("Incomplete dashboard notice patch")
    asset.write_bytes(result)


def build_release(destination,cache,plugins=None,offline=False,progress=None,*,reuse=None):
    destination=external(destination)
    if destination.exists():raise ValueError('Release destination exists')
    plugins=DEFAULT_PLUGINS if plugins is None else plugins
    stage=destination.with_name(destination.name+'.staging-'+secrets.token_hex(5))
    selected=selected_sources(load('sources.json'), plugins)
    dashboard=load('dashboard.json')
    reusable_files=[]
    reusable_targets=set()
    if reuse is not None:
        previous=json.loads((reuse/'release.json').read_text(encoding='utf-8'))
        if previous.get('dashboard')==dashboard:
            reusable_targets={item['target'] for item in selected if item in previous.get('external_sources',())}
            reusable_targets.add(dashboard['target'])
            from fat_fish_management.instance import verify_release
            verify_release(reuse)
            reusable_files=json.loads((reuse/'payload-manifest.json').read_text(encoding='utf-8'))
    def copy_verified_tree(relative):
        if relative not in reusable_targets:return False
        prefix=relative.rstrip('/')+'/'
        matched=False
        for row in reusable_files:
            if row['path'].startswith(prefix):
                output=safe_path(stage,row['path'])
                output.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(safe_path(reuse,row['path']),output)
                matched=True
        if matched and progress:progress('reuse-installed',relative)
        return matched
    stage.mkdir(parents=True)
    try:
        # Only runtime source and pinned assets enter the package. The temporary
        # diagnostics/latency_probe runner is outside the runtime layout.
        shutil.copytree(PROJECT/'src',stage/'src',ignore=shutil.ignore_patterns('__pycache__','*.pyc','latency_probe'))
        (stage/'plugins').mkdir()
        for spec in selected:
            if copy_verified_tree(spec['target']):continue
            archive=acquire(spec,cache,offline,progress)
            target=safe_path(stage,spec['target'])
            selection=spec.get('select')
            if spec['name']=='astrbot':
                # Ship runtime code, root metadata/licenses and every existing
                # patch target. Keep frontend source/docs/test tooling in the
                # pinned source archive, not each installed release.
                patch_paths={x['path'] for x in json.loads((PROJECT/spec['patches']).read_text(encoding='utf-8'))} if spec.get('patches') else set()
                with zipfile.ZipFile(archive) as package:
                    names=[item.filename[len(spec['strip_prefix']):] for item in package.infolist() if not item.is_dir()]
                selection={name for name in names if name.startswith('astrbot/') or '/' not in name or name in patch_paths}
            unpack(archive,target,spec['strip_prefix'],selection)
            apply_patches(target,spec)
            if spec['name']=='selfreply-decision':(target/'__init__.py').write_text('"""Externally acquired GPL-3.0 decision subset; see LICENSE."""\n')
        if 'astrbot_plugin_continuous_message' in plugins:
            patch_debounce_hint(stage/'plugins/astrbot_plugin_continuous_message')
        target=safe_path(stage,dashboard['target'])
        if not target.exists() and not copy_verified_tree(dashboard['target']):
            archive=acquire(dashboard,cache,offline,progress)
            unpack(archive,target,dashboard['strip_prefix'])
        if (target/'assets/version').read_text(encoding='utf-8').strip()!=dashboard['version'] or not (target/'index.html').is_file():
            raise ValueError('Pinned dashboard version/content mismatch')
        patch_market_notice(target)
        shutil.copytree(PROJECT/'plugins/fat_fish_core',stage/'plugins/fat_fish_core',ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
        if 'meme_manager' in plugins:
            catalog=load('starter-memes.json')
            resources=stage/'resources/starter-memes';resources.mkdir(parents=True)
            for row in catalog['files']:
                relative='resources/starter-memes/'+row['path']
                previous_file=safe_path(reuse,relative) if reusable_files else None
                if previous_file and previous_file.is_file() and digest(previous_file)==row['sha256']:
                    acquired=previous_file
                else:
                    acquired=acquire(row,cache,offline,progress)
                output=safe_path(resources,row['path']);output.parent.mkdir(parents=True,exist_ok=True)
                if acquired==previous_file:
                    shutil.copy2(acquired,output)
                else:
                    link_or_copy(acquired,output)
            (resources/'catalog.json').write_text(json.dumps(catalog,ensure_ascii=False),encoding='utf-8')
        vendor=[x for x in selected if x['name']!='selfreply-decision']
        (stage/'release.json').write_text(json.dumps({'schema':1,'project':'Fat-Fish-Assistant','vendor':vendor,'external_sources':selected,'dashboard':dashboard}),encoding='utf-8')
        from fat_fish_management.instance import seal_release
        seal_release(stage);stage.rename(destination)
    except Exception:
        # Keep the failed stage for diagnostics, never expose it as an active release.
        (stage/'BUILD_FAILED').write_text('Not an activatable release; inspect local installation log')
        raise

def clean_environment():
    env=dict(os.environ,PYTHONNOUSERSITE='1',PYTHONUTF8='1',PYTHONIOENCODING='utf-8',SOURCE_DATE_EPOCH='1704067200')
    env.pop('PYTHONHOME',None);env.pop('PYTHONPATH',None)
    return env

def profile_fingerprint(profile):
    # v2 builds the venv at its final versioned path: Windows console launchers
    # embed absolute interpreter paths and must never be moved after installation.
    if profile == 'linux-core':
        data = json.dumps(load('linux-core.json'), sort_keys=True).encode() + b'\0linux-x86_64-cp312-venv-v1'
    else:
        data = (PROJECT/'manifests'/(profile+'.json')).read_bytes() + b'\0venv-layout-v2'
    if profile in {'chat','core'}:data+=(PROJECT/'manifests/build.json').read_bytes()
    return hashlib.sha256(data).hexdigest()

def run_logged(args,log,env=None):
    log.parent.mkdir(parents=True,exist_ok=True)
    with log.open('ab') as f:
        command=list(map(str,args))
        if Path(command[0]).name.lower() in {'python.exe','pythonw.exe','python','python3','python3.12'}:command[1:1]=['-X','utf8']
        proc=subprocess.Popen(command,stdout=f,stderr=subprocess.STDOUT,env=env or clean_environment(),creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        started=time.monotonic()
        while True:
            try:proc.wait(timeout=30);break
            except subprocess.TimeoutExpired:
                print(f'[Fat-Fish-Assistant] 依赖处理仍在运行（{int(time.monotonic()-started)} 秒）；日志：{log.name}',file=sys.stderr,flush=True)
    if proc.returncode:raise RuntimeError('Subprocess failed; inspect '+str(log))

def verify_environment_versions(python,rows,log):
    expected={row['name']:row['version'] for row in rows}
    code="""import importlib.metadata as m,json,re,sys
normalize=lambda name:re.sub(r'[-_.]+','-',name).lower()
installed={normalize(d.metadata['Name']):d.version for d in m.distributions()}
bad={name:{'expected':version,'installed':installed.get(normalize(name))} for name,version in json.loads(sys.argv[1]).items() if installed.get(normalize(name))!=version}
if bad:raise SystemExit('Pinned dependency version mismatch: '+json.dumps(bad,sort_keys=True))
print('All pinned dependency versions match')
"""
    run_logged([python,'-I','-c',code,json.dumps(expected)],log)

def verify_linux_core_host():
    """Admit the supported native runtime before writing an environment."""
    import platform
    import sqlite3

    if not sys.platform.startswith('linux') or platform.machine() != 'x86_64':
        raise ValueError('Linux Core requires x86_64 Linux')
    if sys.implementation.name != 'cpython' or sys.version_info[:2] != (3, 12):
        raise ValueError('Linux Core requires CPython 3.12')
    name, _, version = (os.confstr('CS_GNU_LIBC_VERSION') or '').partition(' ')
    if name != 'glibc' or tuple(map(int, version.split('.')[:2])) < (2, 39):
        raise ValueError('Linux Core requires glibc 2.39 or newer')
    if sqlite3.sqlite_version_info < (3, 51, 3):
        raise ValueError('Linux Core requires CPython linked to SQLite 3.51.3 or newer')


def install_environment(base_python,destination,cache,profile='chat',offline=False,progress=None):
    """Build pinned sdists locally; derive a local lock only from verified inputs."""
    if profile == 'linux-core':
        verify_linux_core_host()
    destination=external(destination);cache=external(cache)
    fingerprint=profile_fingerprint(profile)
    marker=destination/'ffa-environment.json'
    if destination.exists():
        if marker.exists() and json.loads(marker.read_text()).get('lock_sha256')==fingerprint:
            python=destination/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
            verify_environment_versions(python,load(profile+'.json'),destination/'validation.log')
            run_logged([python,'-I','-m','pip','--isolated','check'],destination/'validation.log')
            return python
        partial=destination/'ffa-environment-building.json'
        if not marker.exists() and partial.exists() and json.loads(partial.read_text()).get('lock_sha256')==fingerprint:
            ensure_build_quiet(destination)
            destination.rename(destination.with_name(destination.name+'.failed-'+secrets.token_hex(5)))
        else:raise ValueError('Existing environment is unmanaged or incompatible; no overwrite')
    stage=destination;stage.mkdir(parents=True)
    (stage/'ffa-environment-building.json').write_text(json.dumps({'project':'Fat-Fish-Assistant','lock_sha256':fingerprint}))
    log=stage.parent/(stage.name+'-'+secrets.token_hex(4)+'.log')
    run_logged([base_python,'-I','-m','venv',stage],log)
    python=stage/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
    wheels=cache/(profile+'-wheels');wheels.mkdir(parents=True,exist_ok=True)
    rows=load(profile+'.json');sources=[x for x in rows if x['format']=='sdist'];resolved=[];built=[]
    for row in rows:
        path=acquire(row,cache/'artifacts',offline,progress)
        if row['format']=='wheel':
            target=wheels/path.name
            if target.exists() and digest(target)!=row['sha256']:raise ValueError('Wheel cache hash mismatch')
            if not target.exists():link_or_copy(path,target)
            resolved.append((row['name'],row['version'],row['sha256']))
    if sources:
        tools=load('build.json');tool_cache=cache/'build-tools';tool_cache.mkdir(exist_ok=True)
        for row in tools:
            path=acquire(row,cache/'artifacts',offline,progress)
            target=tool_cache/path.name
            if not target.exists():link_or_copy(path,target)
            if digest(target)!=row['sha256']:raise ValueError('Build tool hash mismatch')
        builder=stage.parent/(stage.name+'-builder')
        run_logged([base_python,'-I','-m','venv',builder],log)
        build_python=builder/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
        tool_lock=builder/'build.lock.txt';tool_lock.write_text('\n'.join(f"{x['name']}=={x['version']} --hash=sha256:{x['sha256']}" for x in tools)+'\n')
        run_logged([build_python,'-I','-m','pip','--isolated','install','--no-cache-dir','--no-compile','--no-index','--no-deps','--find-links',tool_cache,'--require-hashes','-r',tool_lock],log)
        for row in sources:
            if progress:progress('build-from-pinned-source',row['name']+'=='+row['version'])
            source=acquire(row,cache/'artifacts',offline,progress)
            out=stage/(row['name']+'-wheel');out.mkdir()
            run_logged([build_python,'-I','-m','pip','--isolated','wheel','--no-cache-dir','--no-index','--no-deps','--no-build-isolation','--wheel-dir',out,source],log)
            wheel=next(out.glob('*.whl'));hashvalue=digest(wheel)
            shutil.copy2(wheel,wheels/wheel.name)
            resolved.append((row['name'],row['version'],hashvalue))
            built.append({'name':row['name'],'source_sha256':row['sha256'],'wheel_sha256':hashvalue,'file':wheel.name,'build_tools':tools,'source_date_epoch':1704067200})
    lock=stage/'resolved.lock.txt';lock.write_text('\n'.join(f'{n}=={v} --hash=sha256:{h}' for n,v,h in resolved)+'\n')
    if progress:progress('install-locked-packages',profile+': '+str(len(resolved)))
    run_logged([python,'-I','-m','pip','--isolated','install','--no-cache-dir','--no-compile','--no-index','--no-deps','--find-links',wheels,'--require-hashes','-r',lock],log)
    run_logged([python,'-I','-m','pip','--isolated','check'],log)
    verify_environment_versions(python,rows,log)
    (stage/'ffa-environment.json').write_text(json.dumps({'schema_version':1,'profile':profile,'lock_sha256':fingerprint,'activation_layout':'final-versioned-path','locally_built':built}),encoding='utf-8')
    if sources:
        shutil.rmtree(builder)
        for row in sources:shutil.rmtree(stage/(row['name']+'-wheel'))
    return destination/('Scripts/python.exe' if os.name=='nt' else 'bin/python')

def ensure_build_quiet(destination):
    """An interrupted install must not archive a directory still used by an orphan builder."""
    if os.name!='nt':raise RuntimeError('Interrupted environment recovery needs a supported writer probe')
    from fat_fish_management.windows import ensure_no_build_writers
    ensure_no_build_writers(destination)


def extend_core_environment(python,cache,offline=False,progress=None):
    """Add the locked optional wheels without re-downloading/replacing core.

    Caller holds the installation lock and has verified a cleanly stopped
    instance. Optional rows must be disjoint wheels at the same pinned versions.
    """
    python=external(python);destination=python.parents[1];cache=external(cache)
    marker=destination/'ffa-environment.json';before=marker.read_bytes();receipt=json.loads(before)
    if receipt.get('profile')!='core' or receipt.get('lock_sha256')!=profile_fingerprint('core'):raise ValueError('A verified core environment is required')
    core={r['name']:r for r in load('core.json')};full=load('chat.json');extra=[r for r in full if r['name'] not in core]
    if any(r!=core[r['name']] for r in full if r['name'] in core):raise ValueError('Core pins differ; no in-place extension')
    if any(r['format']!='wheel' for r in extra):raise ValueError('Optional source builds need a separate compatibility review')
    log=destination/'optional-install.log'
    verify_environment_versions(python,list(core.values()),log)
    code="import importlib.metadata as m,json;print(json.dumps({d.metadata['Name'].lower().replace('_','-'):d.version for d in m.distributions()}))"
    probe=subprocess.run([str(python),'-I','-c',code],capture_output=True,text=True,check=True,env=clean_environment(),creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    installed=json.loads(probe.stdout);added=[]
    for row in extra:
        name=row['name'].lower().replace('_','-')
        if name in installed and installed[name]!=row['version']:raise ValueError('Unmanaged optional version conflict; no overwrite: '+name)
        if name not in installed:added.append(row['name'])
    wheels=cache/'full-extra-wheels';wheels.mkdir(parents=True,exist_ok=True)
    for row in extra:
        artifact=acquire(row,cache/'artifacts',offline,progress);target=wheels/artifact.name
        if not target.exists():link_or_copy(artifact,target)
        if digest(target)!=row['sha256']:raise ValueError('Optional wheel cache hash mismatch')
    lock=destination/'optional.lock.txt';lock.write_text('\n'.join(f"{r['name']}=={r['version']} --hash=sha256:{r['sha256']}" for r in extra)+'\n')
    backup=destination/'ffa-environment-before-full.json'
    if not backup.exists():backup.write_bytes(before)
    plan_path=destination/'optional-extension.json'
    plan=json.loads(plan_path.read_text()) if plan_path.exists() else {}
    if plan.get('state')=='installing':
        if plan.get('core_lock')!=profile_fingerprint('core') or plan.get('full_lock')!=profile_fingerprint('chat') or set(plan.get('added',[]))-{r['name'] for r in extra}:raise ValueError('Interrupted extension lock mismatch')
        added=plan['added']
    plan={'state':'installing','core_lock':profile_fingerprint('core'),'full_lock':profile_fingerprint('chat'),'added':added}
    plan_path.write_text(json.dumps(plan))
    try:
        run_logged([python,'-I','-m','pip','--isolated','install','--no-cache-dir','--no-compile','--no-index','--no-deps','--find-links',wheels,'--require-hashes','-r',lock],log)
        verify_environment_versions(python,full,log)
        run_logged([python,'-I','-m','pip','--isolated','check'],log)
    except Exception:
        if added:run_logged([python,'-I','-m','pip','--isolated','uninstall','--yes',*added],log)
        verify_environment_versions(python,list(core.values()),log)
        run_logged([python,'-I','-m','pip','--isolated','check'],log)
        raise
    receipt.update(profile='chat',lock_sha256=profile_fingerprint('chat'),extension={'from':'core','added':added,'core_lock_sha256':profile_fingerprint('core')})
    pending=marker.with_suffix('.pending');pending.write_text(json.dumps(receipt),encoding='utf-8');pending.replace(marker)
    plan['state']='completed';plan_path.write_text(json.dumps(plan))
    return python


def rollback_optional_environment(python):
    """Caller must stop services and confirm optional features are disabled."""
    python=external(python);destination=python.parents[1];marker=destination/'ffa-environment.json'
    receipt=json.loads(marker.read_text());backup=destination/'ffa-environment-before-full.json';before=json.loads(backup.read_text())
    if receipt.get('lock_sha256')!=profile_fingerprint('chat') or before.get('lock_sha256')!=profile_fingerprint('core'):raise ValueError('Rollback lock mismatch; no removal')
    core={r['name'] for r in load('core.json')};allowed={r['name']:r for r in load('chat.json') if r['name'] not in core}
    added=receipt.get('extension',{}).get('added',[])
    if receipt.get('extension',{}).get('from')!='core' or set(added)-set(allowed):raise ValueError('Missing verified extension receipt; no removal')
    log=destination/'optional-rollback.log'
    verify_environment_versions(python,[allowed[n] for n in added],log)
    (destination/'ffa-environment-last-full.json').write_bytes(marker.read_bytes())
    if added:run_logged([python,'-I','-m','pip','--isolated','uninstall','--yes',*added],log)
    verify_environment_versions(python,load('core.json'),log)
    run_logged([python,'-I','-m','pip','--isolated','check'],log)
    pending=marker.with_suffix('.pending');pending.write_bytes(backup.read_bytes());pending.replace(marker)
    plan=destination/'optional-extension.json'
    if plan.exists():
        data=json.loads(plan.read_text());data['state']='rolled-back';plan.write_text(json.dumps(data))
