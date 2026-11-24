"""Fixture tests for the opt-in pstack provisioning package (no network, no real $HOME mutations)."""
import copy,importlib.util,json,os,subprocess,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import provision as p


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,ROOT/path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


pstack_cfg=load('pstack_configure','packages/pstack/configure.py')


class PstackProvisionTests(unittest.TestCase):
    def setUp(self):
        self.cfg=copy.deepcopy(p.DEFAULTS)

    def test_defaults_validate_and_invalid_pstack_settings_rejected(self):
        p.validate(copy.deepcopy(self.cfg))
        for bad in (
            'pstack.session_hook="yes"',
            'pstack.overwrite_models=1',
            'pstack.t3_pstack_source="bad source"',
            'pstack.models.panel=[]',
            'pstack.models.default=""',
        ):
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                p.validate(p.override(self.cfg,bad))

    def test_plan_only_pstack_orders_stages_without_side_effects(self):
        result=p.plan(self.cfg,'pstack','all',actual={'ID':'ubuntu'},arch='x86_64')
        self.assertFalse(result['errors'])
        self.assertEqual(
            [(s['stage'],s['component']) for s in result['steps']],
            [('install',c) for c in p.COMPONENTS['pstack']]
            +[('configure',c) for c in p.COMPONENTS['pstack']]
            +[('verify',c) for c in p.COMPONENTS['pstack']],
        )
        if Path('/etc/os-release').is_file():
            with tempfile.TemporaryDirectory() as temp:
                env={**os.environ,'HOME':temp}
                proc=subprocess.run(
                    [str(ROOT/'install.sh'),'--only','pstack','--plan','--json'],
                    env=env,capture_output=True,text=True,
                )
                self.assertEqual(proc.returncode,0,proc.stderr)
                payload=json.loads(proc.stdout)
                self.assertEqual(payload['steps'],result['steps'])
                self.assertEqual(list(Path(temp).iterdir()),[])

    def test_models_sheet_rendering_and_preservation(self):
        sheet_text=pstack_cfg.render_models_sheet(self.cfg)
        self.assertIn('session hook: on\n',sheet_text)
        self.assertIn('feature, refactoring: claudeAgent/claude-opus-5-5 effort=high\n',sheet_text)
        self.assertIn('arena runners: claudeAgent/claude-fable-5-2 effort=high, claudeAgent/claude-opus-5-5 effort=high, antigravity/gemini-4-neon thought_level=xhigh\n',sheet_text)
        with tempfile.TemporaryDirectory() as temp:
            sheet=Path(temp)/'t3-pstack/models.md'
            self.assertTrue(pstack_cfg.configure_t3_sheet(self.cfg,target=sheet))
            self.assertTrue(sheet.is_file())
            sheet.write_text('# custom user sheet\nsession hook: off\n',encoding='utf-8')
            self.assertFalse(pstack_cfg.configure_t3_sheet(self.cfg,target=sheet))
            self.assertIn('# custom user sheet',sheet.read_text(encoding='utf-8'))
            self.cfg['pstack']['overwrite_models']=True
            self.assertTrue(pstack_cfg.configure_t3_sheet(self.cfg,target=sheet))
            self.assertIn('session hook: on',sheet.read_text(encoding='utf-8'))

    def test_t3_ux_updates_preserves_secrets_and_symlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            home=Path(temp)
            userdata=home/'.t3/userdata'
            userdata.mkdir(parents=True)
            real_client=home/'dotfiles-client-settings.json'
            real_client.write_text(json.dumps({'showSkillsInSlashMenu':False,'theme':'dark'}),encoding='utf-8')
            (userdata/'client-settings.json').symlink_to(real_client)
            settings_data={
                'providerInstances':{
                    'claudeAgent':{'driver':'claudeAgent','enabled':True,'config':{'binaryPath':'claude'}},
                    'antigravity_proxy':{'driver':'antigravity','enabled':True,'environment':[{'name':'API_KEY','value':'secret-token','sensitive':True}]},
                },
                'unrelatedKey':42,
            }
            (userdata/'settings.json').write_text(json.dumps(settings_data),encoding='utf-8')
            pstack_cfg.configure_t3_ux(self.cfg,home=home)
            pstack_cfg.configure_t3_ux(self.cfg,home=home)
            self.assertTrue((userdata/'client-settings.json').is_symlink())
            client_out=json.loads(real_client.read_text(encoding='utf-8'))
            self.assertTrue(client_out['showSkillsInSlashMenu'])
            self.assertEqual(client_out['theme'],'dark')
            settings_out=json.loads((userdata/'settings.json').read_text(encoding='utf-8'))
            env=settings_out['providerInstances']['claudeAgent']['environment']
            self.assertEqual(env,[{'name':'CLAUDE_CODE_ENABLE_TODO_TOOLS','value':'1','sensitive':False}])
            self.assertEqual(settings_out['providerInstances']['antigravity_proxy']['environment'][0]['value'],'secret-token')
            self.assertEqual(settings_out['unrelatedKey'],42)
            pstack_cfg.verify_t3_ux(self.cfg,home=home)

    def test_opencode_isolation_and_patching(self):
        with tempfile.TemporaryDirectory() as temp:
            home=Path(temp)
            shared=home/'.agents/skills/shared/SKILL.md'
            shared.parent.mkdir(parents=True)
            shared.write_text('shared skill stays untouched\n',encoding='utf-8')
            oc=home/'.config/opencode'
            (oc/'skills/poteto-mode').mkdir(parents=True)
            (oc/'skills/poteto-mode/SKILL.md').write_text('Read `~/.agents/skills/poteto-mode/SKILL.md` and run opencode2 models.\n',encoding='utf-8')
            (oc/'commands').mkdir(parents=True)
            (oc/'commands/poteto-mode.md').write_text('Fallback `~/.agents/skills/poteto-mode/SKILL.md`\n',encoding='utf-8')
            (oc/'agents').mkdir(parents=True)
            for agent in pstack_cfg.OPENCODE_AGENTS:
                (oc/'agents'/agent).write_text('Load `~/.agents/skills/poteto-mode/SKILL.md`\n',encoding='utf-8')
            changed=pstack_cfg.patch_opencode_tree(oc)
            self.assertEqual(changed,7)
            self.assertEqual(shared.read_text(encoding='utf-8'),'shared skill stays untouched\n')
            skill_txt=(oc/'skills/poteto-mode/SKILL.md').read_text(encoding='utf-8')
            self.assertIn('~/.config/opencode/skills/poteto-mode/SKILL.md',skill_txt)
            self.assertIn('opencode models',skill_txt)
            pstack_cfg.verify_opencode(oc)

    def test_cursor_and_antigravity_cli_trees_from_fixture(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp=Path(temp)
            repo=tmp/'plugins'
            (repo/'pstack/.cursor-plugin').mkdir(parents=True)
            (repo/'pstack/.cursor-plugin/plugin.json').write_text(json.dumps({'name':'pstack','version':'0.15.48','description':'test'}),encoding='utf-8')
            (repo/'pstack/plugin.json').write_text('{"name":"pstack"}\n',encoding='utf-8')
            (repo/'pstack/assets').mkdir(parents=True)
            (repo/'pstack/assets/logo.png').write_bytes(b'png')
            (repo/'pstack/agents').mkdir(parents=True)
            (repo/'pstack/agents/poteto-agent.md').write_text('---\nname: poteto-agent\nmodel: claude-opus-5-5-xhigh-fast\n---\nbody\n',encoding='utf-8')
            (repo/'pstack/skills/poteto-mode').mkdir(parents=True)
            (repo/'pstack/skills/poteto-mode/SKILL.md').write_text('# poteto-mode\n',encoding='utf-8')
            (repo/'cursor-team-kit/skills/deslop').mkdir(parents=True)
            (repo/'cursor-team-kit/skills/deslop/SKILL.md').write_text('# deslop\n',encoding='utf-8')

            cursor_dest=tmp/'home/.cursor/plugins/local/pstack'
            cursor_dest.parent.mkdir(parents=True)
            pstack_cfg.install_cursor_from_tree(repo,cursor_dest)
            self.assertTrue((cursor_dest/'skills/deslop/SKILL.md').is_file())
            pstack_cfg.verify_cursor(cursor_dest)

            agy_dest=tmp/'home/.gemini/config/plugins/pstack'
            agy_dest.parent.mkdir(parents=True)
            pstack_cfg.install_antigravity_cli_from_tree(repo,agy_dest)
            manifest=json.loads((agy_dest/'.antigravity-plugin/plugin.json').read_text(encoding='utf-8'))
            self.assertEqual(manifest['logo'],'assets/logo.png')
            self.assertNotIn('agents',manifest)
            self.assertFalse((agy_dest/'plugin.json').exists())
            self.assertFalse((agy_dest/'.cursor-plugin').exists())
            self.assertNotIn('claude-opus-5-5-xhigh-fast',(agy_dest/'agents/poteto-agent.md').read_text(encoding='utf-8'))
            with patch.object(pstack_cfg.shutil,'which',return_value=None):
                pstack_cfg.verify_antigravity_cli(agy_dest)


if __name__=='__main__':
    unittest.main()
