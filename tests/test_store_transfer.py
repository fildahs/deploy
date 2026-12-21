"""Synthetic restore trials; never touch workspace data volumes."""
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import uuid
from scripts import transfer_stores as pg
ROOT=Path(__file__).resolve().parents[2]
PYTHON=ROOT/'rxchat/api/.venv/bin/python'

def run(*args):
    return subprocess.check_output(args,text=True,stderr=subprocess.PIPE).strip()

class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.containers=[]
        self.temp=tempfile.TemporaryDirectory()
        self.directory=Path(self.temp.name)
    def tearDown(self):
        for name in reversed(self.containers):
            subprocess.run(['docker','rm','-f','-v',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True)
        self.temp.cleanup()
    def container(self,image,*args):
        name='fildah-batch0-test-'+uuid.uuid4().hex[:12]
        run('docker','run','-d','--name',name,*args,image)
        self.containers.append(name)
        return name
    def wait(self,command):
        for _ in range(100):
            try:
                return run(*command)
            except subprocess.CalledProcessError:
                time.sleep(.2)
        self.fail('Synthetic store did not become ready')
    def test_postgres_restore_sequences_extensions_resume_and_no_overwrite(self):
        source=self.container('postgres:16-alpine','-e','POSTGRES_USER=rxchat','-e','POSTGRES_DB=rxchat','-e','POSTGRES_HOST_AUTH_METHOD=trust')
        target=self.container('pgvector/pgvector:0.8.1-pg16','-e','POSTGRES_USER=fildah','-e','POSTGRES_DB=postgres','-e','POSTGRES_HOST_AUTH_METHOD=trust')
        for container,user,db in ((source,'rxchat','rxchat'),(target,'fildah','postgres')):
            self.wait(['docker','exec',container,'psql','-U',user,'-d',db,'-Atc','SELECT 1'])
        pg.sql(source,'rxchat','rxchat',"CREATE EXTENSION pgcrypto; CREATE TABLE chats (id bigserial PRIMARY KEY, body text NOT NULL); INSERT INTO chats(body) VALUES ('synthetic only'), ('unicode — test'); SELECT nextval('chats_id_seq');")
        pg.transfer(source,target,'fildah',self.directory/'backup')
        self.assertEqual(pg.manifest(source,'rxchat','rxchat'),pg.manifest(target,'fildah','fildah_rxchat'))
        self.assertTrue((self.directory/'backup/postgres-verified.json').exists())
        pg.transfer(source,target,'fildah',self.directory/'backup')
        with self.assertRaisesRegex(RuntimeError,'already exists'):
            pg.transfer(source,target,'fildah',self.directory/'other-backup')
        pg.sql(source,'rxchat','rxchat',"INSERT INTO chats(body) VALUES ('changed source')")
        with self.assertRaisesRegex(RuntimeError,'differs'):
            pg.transfer(source,target,'fildah',self.directory/'backup')
        self.assertEqual(pg.sql(target,'fildah','fildah_rxchat','SELECT count(*) FROM chats').strip(),b'2')
    def test_redis_preserves_sessions_queue_ttl_and_other_app_refuses_unacked_overwrite(self):
        if not PYTHON.exists():
            self.skipTest('RxChat venv required for redis-py restore trial')
        source=self.container('redis:7-alpine','-p','127.0.0.1::6379')
        target=self.container('redis:7-alpine','-p','127.0.0.1::6379')
        for container in (source,target):
            self.wait(['docker','exec',container,'redis-cli','PING'])
        def url(container,db):
            port=json.loads(run('docker','inspect',container))[0]['NetworkSettings']['Ports']['6379/tcp'][0]['HostPort']
            return f'redis://127.0.0.1:{port}/{db}'
        source_url,target_url=url(source,0),url(target,1)
        client=['docker','exec',source,'redis-cli']
        run(*client,'SET','session:synthetic','data','EX','120')
        run(*client,'LPUSH','celery','synthetic-task')
        run(*client,'HSET','unacked','synthetic-id','synthetic-work')
        run('docker','exec',target,'redis-cli','-n','2','SET','other-app','untouched')
        transfer=[str(PYTHON),str(ROOT/'deploy/scripts/transfer_redis.py'),source_url,target_url,str(self.directory/'backup')]
        failure=subprocess.run(transfer,capture_output=True,text=True)
        self.assertNotEqual(failure.returncode,0)
        self.assertIn('unacknowledged',failure.stderr)
        run(*client,'DEL','unacked')
        subprocess.run(transfer,check=True,stdout=subprocess.DEVNULL)
        self.assertEqual(run('docker','exec',target,'redis-cli','-n','1','GET','session:synthetic'),'data')
        self.assertEqual(run('docker','exec',target,'redis-cli','-n','1','LRANGE','celery','0','-1'),'synthetic-task')
        self.assertGreater(int(run('docker','exec',target,'redis-cli','-n','1','PTTL','session:synthetic')),100000)
        self.assertEqual(run('docker','exec',target,'redis-cli','-n','2','GET','other-app'),'untouched')
        self.assertEqual(run(*client,'GET','session:synthetic'),'data')
        failure=subprocess.run(transfer,capture_output=True,text=True)
        self.assertNotEqual(failure.returncode,0)
        self.assertIn('not empty',failure.stderr)
