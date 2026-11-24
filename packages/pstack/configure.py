#!/usr/bin/python3
"""Scoped pstack provisioning across T3 Code (Claude, Codex, Antigravity), OpenCode, Cursor, and Antigravity CLI."""
import json,os,re,shutil,subprocess,sys,tempfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from provision_support import config

PSTACK_ROLES=(
    ('feature, refactoring','default'),
    ('bug-fix','default'),
    ('perf-issue','default'),
    ('hillclimb','default'),
    ('judgment and prose','default'),
    ('swarm workers','swarm_workers'),
    ('arena runners','panel'),
    ('arena cross-judge pool','judges'),
    ('interrogate reviewers','panel'),
)
OPENCODE_SUBDIRS=('skills','agents','commands')
OPENCODE_AGENTS=('ci-watcher.md','comment-sicko.md','poteto-agent.md','poteto-judge.md','thermo-nuclear-code-quality-review.md')
ENV_TODO_NAME='CLAUDE_CODE_ENABLE_TODO_TOOLS'


def _run(cmd,cwd=None,env=None):
    result=subprocess.run(list(cmd),cwd=cwd,env=env,check=False)
    if result.returncode:raise RuntimeError(Path(cmd[0]).name+' failed with exit code '+str(result.returncode))
    return result


def _write_json_atomic(path,data,mode=0o600):
    target=path.resolve() if path.exists() else path
    target.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='.'+target.name+'.agentic-',dir=target.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as out:
            if os.name=='posix':os.fchmod(out.fileno(),mode)
            json.dump(data,out,indent=2);out.write('\n');out.flush();os.fsync(out.fileno())
        os.replace(name,target)
    finally:
        if os.path.exists(name):os.unlink(name)


def _swap_dir(staging,dest):
    dest.parent.mkdir(parents=True,exist_ok=True)
    backup=None
    if dest.exists() or dest.is_symlink():
        backup=dest.parent/f'.{dest.name}.agentic-old-{os.getpid()}'
        if backup.exists():shutil.rmtree(backup)
        os.replace(dest,backup)
    try:
        os.replace(staging,dest)
    except Exception:
        if backup and backup.exists() and not dest.exists():os.replace(backup,dest)
        raise
    if backup and backup.exists():shutil.rmtree(backup,ignore_errors=True)


def clone_repo(url,dest):
    if not shutil.which('git'):raise RuntimeError('git is required')
    _run(['git','clone','--depth','1',url,str(dest)])


def install_t3(cfg):
    if not shutil.which('npx'):raise RuntimeError('npx is required for pstack.t3 (install base.node first)')
    claude_bin=shutil.which('claude')
    if claude_bin:
        installed=Path.home()/'.claude/plugins/installed_plugins.json'
        has_upstream=False
        if installed.is_file():
            try:has_upstream='pstack@cursor-plugins' in (json.loads(installed.read_text()).get('plugins') or {})
            except (OSError,json.JSONDecodeError):has_upstream=False
        if has_upstream:
            subprocess.run([claude_bin,'plugin','uninstall','pstack@cursor-plugins'],check=False)
    _run(['npx','-y',cfg['pstack']['t3_pstack_source'],'install'])


def patch_opencode_tree(opencode_dir):
    opencode_dir=Path(opencode_dir)
    patched=0
    for sub in OPENCODE_SUBDIRS:
        root=opencode_dir/sub
        if not root.exists():continue
        for item in root.rglob('*'):
            if not item.is_file():continue
            try:text=item.read_text(encoding='utf-8')
            except UnicodeDecodeError:continue
            updated=text.replace('opencode2','opencode').replace('~/.agents/skills','~/.config/opencode/skills')
            if updated!=text:
                item.write_text(updated,encoding='utf-8')
                patched+=1
    return patched


def install_opencode(cfg):
    for tool in ('git','bash','python3','node'):
        if not shutil.which(tool):raise RuntimeError(f'{tool} is required for pstack.opencode')
    opencode_dir=Path.home()/'.config/opencode'
    with tempfile.TemporaryDirectory(prefix='agentic-pstack-opencode-') as tmp:
        repo=Path(tmp)/'pstack-opencode'
        clone_repo(cfg['pstack']['opencode_pstack_repo'],repo)
        env=os.environ.copy()
        env['PSTACK_SKILLS_DIR']=str(opencode_dir/'skills')
        env['OPENCODE_AGENTS_DIR']=str(opencode_dir/'agents')
        env['OPENCODE_COMMANDS_DIR']=str(opencode_dir/'commands')
        _run(['bash',str(repo/'install.sh')],cwd=repo,env=env)
    patched=patch_opencode_tree(opencode_dir)
    print(f'opencode: installed isolated pstack under {opencode_dir} (patched {patched} files)')


def _copy_pstack_tree(plugins_repo,staging):
    pstack_src=Path(plugins_repo)/'pstack'
    if not pstack_src.is_dir():raise RuntimeError('Upstream plugins repository missing pstack/ directory')
    shutil.copytree(pstack_src,staging)
    kit_skills=Path(plugins_repo)/'cursor-team-kit/skills'
    dest_skills=staging/'skills'
    dest_skills.mkdir(parents=True,exist_ok=True)
    if kit_skills.is_dir():
        for entry in kit_skills.iterdir():
            target=dest_skills/entry.name
            if not target.exists():shutil.copytree(entry,target)


def install_cursor_from_tree(plugins_repo,dest):
    dest=Path(dest)
    with tempfile.TemporaryDirectory(prefix='.pstack-cursor-',dir=dest.parent if dest.parent.exists() else None) as tmp:
        staging=Path(tmp)/'pstack'
        _copy_pstack_tree(plugins_repo,staging)
        _swap_dir(staging,dest)


def install_antigravity_cli_from_tree(plugins_repo,dest):
    dest=Path(dest)
    with tempfile.TemporaryDirectory(prefix='.pstack-agy-',dir=dest.parent if dest.parent.exists() else None) as tmp:
        staging=Path(tmp)/'pstack'
        _copy_pstack_tree(plugins_repo,staging)
        cursor_manifest=staging/'.cursor-plugin/plugin.json'
        src=json.loads(cursor_manifest.read_text(encoding='utf-8')) if cursor_manifest.is_file() else {}
        manifest={
            'name':'pstack',
            'description':src.get('description','pstack engineering workflows for Antigravity'),
            'version':src.get('version','0.15.48'),
            'author':src.get('author',{'name':'Lauren Tan'}),
            'skills':'./skills/',
        }
        if (staging/'assets/logo.png').is_file():manifest['logo']='assets/logo.png'
        ag_dir=staging/'.antigravity-plugin'
        ag_dir.mkdir(parents=True,exist_ok=True)
        (ag_dir/'plugin.json').write_text(json.dumps(manifest,indent=2)+'\n',encoding='utf-8')
        if (staging/'.cursor-plugin').exists():shutil.rmtree(staging/'.cursor-plugin')
        if (staging/'plugin.json').exists():(staging/'plugin.json').unlink()
        poteto_agent=staging/'agents/poteto-agent.md'
        if poteto_agent.is_file():
            # Upstream Cursor slug (claude-opus-5-5-xhigh-fast) is rejected by agy agent loader.
            text=re.sub(r'^model:.*\n','',poteto_agent.read_text(encoding='utf-8'),flags=re.MULTILINE)
            poteto_agent.write_text(text,encoding='utf-8')
        _swap_dir(staging,dest)


def install_from_cursor_plugins(cfg,component):
    home=Path.home()
    with tempfile.TemporaryDirectory(prefix='agentic-cursor-plugins-') as tmp:
        repo=Path(tmp)/'cursor-plugins'
        clone_repo(cfg['pstack']['cursor_plugins_repo'],repo)
        if component=='cursor':
            dest=home/'.cursor/plugins/local/pstack'
            dest.parent.mkdir(parents=True,exist_ok=True)
            install_cursor_from_tree(repo,dest)
            print(f'cursor: installed upstream pstack to {dest}')
        else:
            dest=home/'.gemini/config/plugins/pstack'
            dest.parent.mkdir(parents=True,exist_ok=True)
            install_antigravity_cli_from_tree(repo,dest)
            print(f'antigravity-cli: installed standalone pstack to {dest}')


def render_models_sheet(cfg):
    pcfg=cfg['pstack']
    models=pcfg['models']
    lines=['# t3-pstack model overrides','',f"session hook: {'on' if pcfg['session_hook'] else 'off'}"]
    for role,key in PSTACK_ROLES:
        value=models[key]
        rendered=', '.join(value) if isinstance(value,list) else value
        lines.append(f'{role}: {rendered}')
    return '\n'.join(lines)+'\n'


def sheet_path():
    xdg=os.environ.get('XDG_CONFIG_HOME','').strip()
    base=Path(xdg).expanduser() if xdg else Path.home()/'.config'
    return base/'t3-pstack/models.md'


def configure_t3_sheet(cfg,target=None):
    target=Path(target) if target else sheet_path()
    if target.exists() and not cfg['pstack']['overwrite_models']:
        print(f't3: preserved existing model sheet at {target}')
        return False
    target.parent.mkdir(parents=True,exist_ok=True)
    text=render_models_sheet(cfg)
    fd,name=tempfile.mkstemp(prefix='.models.agentic-',dir=target.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as out:
            if os.name=='posix':os.fchmod(out.fileno(),0o644)
            out.write(text);out.flush();os.fsync(out.fileno())
        os.replace(name,target)
    finally:
        if os.path.exists(name):os.unlink(name)
    print(f't3: wrote model sheet to {target}')
    return True


def configure_t3_ux(cfg,home=None):
    home=Path(home) if home else Path.home()
    pcfg=cfg['pstack']
    userdata=home/'.t3/userdata'
    client_path=userdata/'client-settings.json'
    if pcfg['show_skills_in_slash_menu']:
        if client_path.exists():
            data=json.loads(client_path.read_text(encoding='utf-8'))
            if data.get('showSkillsInSlashMenu') is not True:
                data['showSkillsInSlashMenu']=True
                _write_json_atomic(client_path,data,mode=0o600)
                print(f't3-ux: enabled showSkillsInSlashMenu in {client_path}')
        elif userdata.is_dir():
            _write_json_atomic(client_path,{'showSkillsInSlashMenu':True},mode=0o600)
            print(f't3-ux: created {client_path} with showSkillsInSlashMenu=true')
    settings_path=userdata/'settings.json'
    if pcfg['claude_todo_tools'] and settings_path.exists():
        settings=json.loads(settings_path.read_text(encoding='utf-8'))
        claude=(settings.get('providerInstances') or {}).get('claudeAgent')
        if isinstance(claude,dict):
            env_list=claude.setdefault('environment',[])
            if not any(isinstance(e,dict) and e.get('name')==ENV_TODO_NAME for e in env_list):
                env_list.append({'name':ENV_TODO_NAME,'value':'1','sensitive':False})
                _write_json_atomic(settings_path,settings,mode=0o600)
                print(f't3-ux: added {ENV_TODO_NAME}=1 to {settings_path}')


def verify_t3(cfg,target=None):
    target=Path(target) if target else sheet_path()
    if not target.is_file():raise RuntimeError(f'Missing T3 model sheet: {target}')
    lines=[l for l in target.read_text(encoding='utf-8').splitlines() if l.strip() and not l.startswith('#')]
    if not any(l.startswith('session hook: ') for l in lines):
        raise RuntimeError(f'Invalid T3 model sheet (missing session hook): {target}')
    if shutil.which('npx'):_run(['npx','-y',cfg['pstack']['t3_pstack_source'],'doctor'])
    else:print('t3: sheet verified (npx absent; skipped doctor CLI)')


def verify_t3_ux(cfg,home=None):
    home=Path(home) if home else Path.home()
    pcfg=cfg['pstack']
    userdata=home/'.t3/userdata'
    client_path=userdata/'client-settings.json'
    settings_path=userdata/'settings.json'
    if pcfg['show_skills_in_slash_menu'] and client_path.exists():
        data=json.loads(client_path.read_text(encoding='utf-8'))
        if data.get('showSkillsInSlashMenu') is not True:
            raise RuntimeError('showSkillsInSlashMenu is not true in '+str(client_path))
    if pcfg['claude_todo_tools'] and settings_path.exists():
        settings=json.loads(settings_path.read_text(encoding='utf-8'))
        claude=(settings.get('providerInstances') or {}).get('claudeAgent')
        if isinstance(claude,dict):
            env_list=claude.get('environment') or []
            if not any(isinstance(e,dict) and e.get('name')==ENV_TODO_NAME for e in env_list):
                raise RuntimeError(f'{ENV_TODO_NAME} missing from claudeAgent environment in {settings_path}')
    print('t3-ux: verified')


def verify_opencode(opencode_dir=None):
    opencode_dir=Path(opencode_dir) if opencode_dir else Path.home()/'.config/opencode'
    skill=opencode_dir/'skills/poteto-mode/SKILL.md'
    if not skill.is_file():raise RuntimeError(f'Missing OpenCode poteto-mode skill: {skill}')
    for agent in OPENCODE_AGENTS:
        if not (opencode_dir/'agents'/agent).is_file():
            raise RuntimeError(f'Missing OpenCode agent: {opencode_dir / "agents" / agent}')
    for sub in OPENCODE_SUBDIRS:
        root=opencode_dir/sub
        if not root.exists():continue
        for item in root.rglob('*'):
            if not item.is_file():continue
            try:text=item.read_text(encoding='utf-8')
            except UnicodeDecodeError:continue
            if 'opencode2' in text or '~/.agents/skills' in text:
                raise RuntimeError(f'Unpatched OpenCode reference in {item}')
    print('opencode: verified isolated pstack install')


def verify_cursor(plugin_dir=None):
    plugin_dir=Path(plugin_dir) if plugin_dir else Path.home()/'.cursor/plugins/local/pstack'
    for rel in ('.cursor-plugin/plugin.json','skills/poteto-mode/SKILL.md'):
        if not (plugin_dir/rel).is_file():raise RuntimeError(f'Missing Cursor pstack artifact: {plugin_dir / rel}')
    print('cursor: verified local plugin')


def verify_antigravity_cli(plugin_dir=None):
    plugin_dir=Path(plugin_dir) if plugin_dir else Path.home()/'.gemini/config/plugins/pstack'
    for rel in ('.antigravity-plugin/plugin.json','skills/poteto-mode/SKILL.md'):
        if not (plugin_dir/rel).is_file():raise RuntimeError(f'Missing Antigravity CLI artifact: {plugin_dir / rel}')
    if (plugin_dir/'hooks.json').exists():
        raise RuntimeError(f'Unexpected T3 hooks.json in standalone Antigravity plugin: {plugin_dir}')
    if shutil.which('agy'):_run(['agy','plugin','validate',str(plugin_dir)])
    else:print('antigravity-cli: verified files (agy CLI absent)')


def main():
    stage,component=sys.argv[1:3]
    cfg=config()
    if stage=='install':
        if component=='t3':install_t3(cfg)
        elif component=='opencode':install_opencode(cfg)
        elif component in ('cursor','antigravity-cli'):install_from_cursor_plugins(cfg,component)
        elif component=='t3-ux':print('t3-ux: no binaries to install')
        else:raise ValueError('Unknown component: '+component)
    elif stage=='configure':
        if component=='t3':configure_t3_sheet(cfg)
        elif component=='t3-ux':configure_t3_ux(cfg)
        elif component in ('opencode','cursor','antigravity-cli'):print(f'{component}: configured during install')
        else:raise ValueError('Unknown component: '+component)
    elif stage=='verify':
        if component=='t3':verify_t3(cfg)
        elif component=='t3-ux':verify_t3_ux(cfg)
        elif component=='opencode':verify_opencode()
        elif component=='cursor':verify_cursor()
        elif component=='antigravity-cli':verify_antigravity_cli()
        else:raise ValueError('Unknown component: '+component)
    else:
        raise ValueError('Unknown stage: '+stage)


if __name__=='__main__':
    try:main()
    except (OSError,ValueError,RuntimeError,json.JSONDecodeError) as error:
        print('pstack setup failed: '+(str(error) if isinstance(error,(ValueError,RuntimeError)) else type(error).__name__),file=sys.stderr)
        sys.exit(1)
