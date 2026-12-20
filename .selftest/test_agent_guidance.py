# -*- coding: utf-8 -*-
"""kb init 注入 AGENTS.md 协作契约的回归测试。只操作临时目录。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
KB = ROOT / 'kb.py'
TEMPLATE = ROOT / 'AGENTS.template.md'
BEGIN = '<!-- kb:guidance:begin -->'
END = '<!-- kb:guidance:end -->'


def run_kb(cwd, *args):
    """像 kb.ps1 一样从 cwd 向上找 .kb/config.json，再运行真实 Python 入口。"""
    cwd = Path(cwd).resolve()
    env = dict(os.environ)
    for key in ('KB_ROOT', 'KB_REPO', 'KB_ROOT_DOCS', 'KB_EXTRA_ROOT'):
        env.pop(key, None)
    env['PYTHONIOENCODING'] = 'utf-8'
    for root in (cwd, *cwd.parents):
        cfg_path = root / '.kb' / 'config.json'
        if not cfg_path.is_file():
            continue
        cfg = json.loads(cfg_path.read_text(encoding='utf-8')).get('kb') or {}
        kb_root = Path(cfg.get('root') or 'docs/kb')
        env['KB_ROOT'] = str(kb_root if kb_root.is_absolute() else root / kb_root)
        env['KB_REPO'] = str(root)
        docs = []
        for d in cfg.get('rootDocs') or []:
            p = Path(d)
            docs.append(str(p if p.is_absolute() else root / p).replace('\\', '/'))
        if docs:
            env['KB_ROOT_DOCS'] = ';'.join(docs)
        break
    return subprocess.run([sys.executable, str(KB), *args], cwd=str(cwd), env=env,
                          capture_output=True, text=True, encoding='utf-8', timeout=90)


class AgentGuidanceTests(unittest.TestCase):
    def test_fresh_init_injects_contract_and_builds_usable_kb(self):
        with tempfile.TemporaryDirectory(prefix='kb-guidance-') as td:
            r = run_kb(td, 'init')
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            agents = (Path(td) / 'AGENTS.md').read_bytes()
            self.assertEqual(agents.count(BEGIN.encode()), 1)
            self.assertEqual(agents.count(END.encode()), 1)
            self.assertIn(TEMPLATE.read_text(encoding='utf-8').strip().encode('utf-8'), agents)
            cfg = json.loads((Path(td) / '.kb' / 'config.json').read_text(encoding='utf-8'))
            self.assertEqual(cfg['kb']['rootDocs'], ['AGENTS.md'])
            for rel in ('docs/kb/HOT.md', 'docs/kb/CONTEXT.md', 'docs/kb/AUTOLOAD.md', 'docs/kb/.index/kb.sqlite'):
                self.assertTrue((Path(td) / rel).is_file(), rel)
            state = run_kb(td, 'status')
            self.assertEqual(state.returncode, 0, state.stderr)
            self.assertIn('fts=fts5', state.stdout)

    def test_repeated_init_is_byte_idempotent(self):
        with tempfile.TemporaryDirectory(prefix='kb-guidance-') as td:
            self.assertEqual(run_kb(td, 'init').returncode, 0)
            agents = (Path(td) / 'AGENTS.md').read_bytes()
            cfg = (Path(td) / '.kb' / 'config.json').read_bytes()
            r = run_kb(td, 'init')
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn('已是最新', r.stdout)
            self.assertEqual((Path(td) / 'AGENTS.md').read_bytes(), agents)
            self.assertEqual((Path(td) / '.kb' / 'config.json').read_bytes(), cfg)

    def test_existing_lf_file_is_appended_without_changing_user_text(self):
        with tempfile.TemporaryDirectory(prefix='kb-guidance-') as td:
            path = Path(td) / 'AGENTS.md'
            orig = '# 自定义规则\n\n不要改动这段。\n没有结尾换行'.encode('utf-8')
            path.write_bytes(orig)
            self.assertEqual(run_kb(td, 'init').returncode, 0)
            out = path.read_bytes()
            self.assertTrue(out.startswith(orig + b'\n\n' + BEGIN.encode()))
            self.assertTrue(out.endswith(END.encode() + b'\n'))
            self.assertEqual(out.count(BEGIN.encode()), 1)
            cfg = json.loads((Path(td) / '.kb' / 'config.json').read_text(encoding='utf-8'))
            self.assertEqual(cfg['kb']['rootDocs'], ['AGENTS.md'])

    def test_existing_crlf_bom_is_preserved(self):
        with tempfile.TemporaryDirectory(prefix='kb-guidance-') as td:
            path = Path(td) / 'AGENTS.md'
            orig = b'\xef\xbb\xbf' + '# 项目规则\r\n\r\n保持这一行。\r\n'.encode('utf-8')
            path.write_bytes(orig)
            self.assertEqual(run_kb(td, 'init').returncode, 0)
            out = path.read_bytes()
            self.assertTrue(out.startswith(orig))
            self.assertIn(b'\r\n' + BEGIN.encode() + b'\r\n', out)
            body = out[3:].decode('utf-8')
            self.assertNotIn('\n', body.replace('\r\n', ''))
            self.assertEqual(run_kb(td, 'init').returncode, 0)
            self.assertEqual(path.read_bytes(), out)

    def test_managed_block_updates_but_custom_config_and_surrounding_text_survive(self):
        with tempfile.TemporaryDirectory(prefix='kb-guidance-') as td:
            root = Path(td)
            self.assertEqual(run_kb(td, 'init').returncode, 0)
            cfg_path = root / '.kb' / 'config.json'
            cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            cfg['kb']['context'] = {'preset': 'lean', 'custom': 7}
            cfg_bytes = (json.dumps(cfg, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
            cfg_path.write_bytes(cfg_bytes)
            prefix = '# 自定义\n\n用户前文\n\n'
            suffix = '\n\n## 我的尾巴\n\n保留。\n'
            old = (prefix + BEGIN + '\n旧版指引\n' + END + suffix).encode('utf-8')
            agents = root / 'AGENTS.md'
            agents.write_bytes(old)
            r = run_kb(td, 'init')
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            out = agents.read_text(encoding='utf-8')
            self.assertTrue(out.startswith(prefix + BEGIN + '\n'))
            self.assertTrue(out.endswith(END + suffix))
            self.assertNotIn('旧版指引', out)
            self.assertIn(TEMPLATE.read_text(encoding='utf-8').strip(), out)
            self.assertEqual(cfg_path.read_bytes(), cfg_bytes)
            r = run_kb(td, 'init')
            self.assertIn('已是最新', r.stdout)
            self.assertEqual(agents.read_bytes(), out.encode('utf-8'))

    def test_init_can_create_a_new_target_directory(self):
        with tempfile.TemporaryDirectory(prefix='kb-guidance-') as td:
            target = Path(td) / 'nested' / 'new-project'
            r = run_kb(td, 'init', '--dir', str(target))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue((target / '.kb' / 'config.json').is_file())
            self.assertEqual((target / 'AGENTS.md').read_bytes().count(BEGIN.encode()), 1)
            self.assertTrue((target / 'docs' / 'kb' / '.index' / 'kb.sqlite').is_file())

    def test_broken_or_duplicate_markers_refuse_write(self):
        cases = [
            '# 自有规则\n\n' + BEGIN + '\n未闭合\n',
            '# 自有规则\n\n' + END + '\n',
            BEGIN + '\n一\n' + END + '\n\n' + BEGIN + '\n二\n' + END + '\n',
        ]
        for original in cases:
            with self.subTest(original=original):
                with tempfile.TemporaryDirectory(prefix='kb-guidance-') as td:
                    path = Path(td) / 'AGENTS.md'
                    path.write_bytes(original.encode('utf-8'))
                    r = run_kb(td, 'init')
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertEqual(path.read_bytes(), original.encode('utf-8'))
                    self.assertFalse((Path(td) / '.kb' / 'config.json').exists())
                    self.assertEqual(list(Path(td).glob('*.tmp')), [])

    def test_new_note_default_body_and_searchable_after_build_and_reindex(self):
        with tempfile.TemporaryDirectory(prefix='kb-guidance-') as td:
            self.assertEqual(run_kb(td, 'init').returncode, 0)
            r = run_kb(td, 'new', '--title', '样例：模板要求写清动机与证据边界', '--key', 'guidance-demo',
                       '--scope', 'system', '--impact', 'med', '--tags', 'kb,规范')
            self.assertEqual(r.returncode, 0, r.stderr)
            leaf = Path(r.stdout.strip())
            text = leaf.read_text(encoding='utf-8')
            for heading in ('## 动机与适用', '## 如何读懂与动手', '## 机制与边界', '## 取舍与未采用方案'):
                self.assertIn(heading, text)
            b = run_kb(td, 'build')
            self.assertEqual(b.returncode, 0, b.stdout + b.stderr)
            x = run_kb(td, 'reindex')
            self.assertEqual(x.returncode, 0, x.stdout + x.stderr)
            q = run_kb(td, 'query', '模板', '证据', '--top', '3')
            self.assertEqual(q.returncode, 0, q.stderr)
            self.assertIn('key=guidance-demo', q.stdout)
            ck = run_kb(td, 'check')
            self.assertEqual(ck.returncode, 0, ck.stdout + ck.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
