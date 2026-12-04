#!/usr/bin/env python3
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import struct
import zlib
import subprocess
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('evidence', Path(__file__).with_name('pr-evidence.py'))
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)

class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.media = self.root/'fixture.png'
        def chunk(kind, data): return struct.pack('>I',len(data))+kind+data+struct.pack('>I',zlib.crc32(kind+data)&0xffffffff)
        self.media.write_bytes(b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',1,1,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(b'\0\xff\0\0'))+chunk(b'IEND',b''))
        self.manifest = self.root/'evidence.json'
        self.data = dict(issue='MAT-1', head='test-head', mode='ui', environment='synthetic test', captured_at='2026-01-01T00:00:00Z', scenario='validator fixture, not UI evidence', limitations='not an actual screenshot', artifacts=[dict(path=str(self.media), sha256=hashlib.sha256(self.media.read_bytes()).hexdigest(), url='https://example.test/test-only')])
    def check(self):
        self.manifest.write_text(json.dumps(self.data))
        evidence.validate(self.manifest, 'MAT-1', 'test-head')
    def test_index_and_worktree_are_independently_pinned(self):
        repo=self.root/'repo'; repo.mkdir()
        def git(*args): return subprocess.check_output(['git','-C',str(repo),*args],stderr=subprocess.DEVNULL)
        git('init'); git('config','user.email','test@example.test'); git('config','user.name','Synthetic test')
        app=repo/'app'; app.write_text('original'); git('add','app'); git('commit','-m','fixture')
        original=evidence.subject_digest(repo)
        app.write_text('different staged code'); git('add','app'); app.write_text('original')
        self.assertNotEqual(original,evidence.subject_digest(repo))
    def test_media_decoder_restricts_formats_and_protocols(self):
        fake=type('Result',(),{'stdout':'{"streams":[{"codec_type":"video","width":1,"height":1}]}'})()
        with patch.object(evidence.subprocess,'run',return_value=fake) as run:
            evidence.decode_media(self.media,b'\xff\xd8\xffsynthetic')
        self.assertEqual(run.call_count,2)
        for call in run.call_args_list:
            command=call.args[0]
            self.assertEqual(command[command.index('-protocol_whitelist')+1],'file,pipe')
            self.assertEqual(command[command.index('-format_whitelist')+1],'mov,matroska,webm,jpeg_pipe')
    def test_playlist_rejected_without_decoder(self):
        with patch.object(evidence.subprocess,'run') as run:
            with self.assertRaises(ValueError): evidence.decode_media(self.media,b'#EXTM3U\nhttps://example.test/private')
            run.assert_not_called()
    def unavailable(self):
        log=self.root/'check.log'; log.write_text('actual test-run fixture result')
        self.data.update(mode='unavailable', unavailable_reason='No supported capture browser', alternative_validation=[dict(command='fixture validator',result='PASS',log_path=str(log),sha256=hashlib.sha256(log.read_bytes()).hexdigest())])
        self.data.pop('artifacts')
    def test_unavailable_with_alternative_validation(self):
        self.unavailable(); self.check()
    def test_unavailable_requires_reason(self):
        self.unavailable(); self.data['unavailable_reason']=''
        with self.assertRaises(ValueError): self.check()
    def test_unavailable_requires_real_log(self):
        self.unavailable(); self.data['alternative_validation'][0]['sha256']='invented'
        with self.assertRaises(ValueError): self.check()
    def test_valid_structure(self): self.check()
    def test_header_only(self):
        self.media.write_bytes(b'\x89PNG\r\n\x1a\n')
        with self.assertRaises(ValueError): self.check()
    def test_backend_reason_required(self):
        self.data.update(mode='backend-only', limitations='')
        with self.assertRaises(ValueError): self.check()
    def test_missing_artifacts(self):
        self.data['artifacts']=[]
        with self.assertRaises(ValueError): self.check()
    def test_mismatch_head(self):
        self.data['head']='stale'
        with self.assertRaises(ValueError): self.check()
    def test_hash_tamper(self):
        self.media.write_bytes(b'\x89PNG\r\n\x1a\ntampered')
        with self.assertRaises(ValueError): self.check()
    def test_log_not_media(self):
        self.media.write_text('passed')
        with self.assertRaises(ValueError): self.check()
    def test_local_link(self):
        self.data['artifacts'][0]['url']='file:///tmp/evidence.png'
        with self.assertRaises(ValueError): self.check()
    def test_missing_file(self):
        self.media.unlink()
        with self.assertRaises(ValueError): self.check()
    def test_future_timestamp(self):
        self.data['captured_at']='2999-01-01T00:00:00Z'
        with self.assertRaises(ValueError): self.check()
    def test_wrong_issue(self):
        self.data['issue']='MAT-2'
        with self.assertRaises(ValueError): self.check()

if __name__ == '__main__': unittest.main()
