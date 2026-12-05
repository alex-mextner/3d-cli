#!/usr/bin/env python3
"""Fresh live archive verification + streamed byte proof + exact reviewed backup deletion."""
from __future__ import annotations
import os,sys,json,hashlib,subprocess,shlex,tarfile,threading,datetime,logging,atexit,re,uuid
from pathlib import Path
os.umask(0o077);S=Path('/home/ultra/.local/state/conloca-worktree-cleanup-20261204/odroid');L=Path('/tmp/odroid-backup-cleanup-20261205');L.mkdir(mode=0o700,exist_ok=True)
stamp=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:10];log=L/('remove-batch-local-'+stamp+'.log');logging.basicConfig(level=logging.INFO,format='%(asctime)s %(message)s',handlers=[logging.FileHandler(log),logging.StreamHandler()]);logging.info('start log=%s',log);atexit.register(lambda:logging.info('complete log=%s',log));sys.excepthook=lambda t,v,tb:logging.error('failure %s %s',t.__name__,str(v)[:1200])
label=sys.argv[1];mode=sys.argv[2] if len(sys.argv)>2 else 'verify'
if not label or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-' for c in label) or mode not in ['verify','execute']:raise RuntimeError('Invalid batch or mode')
planfile=S/('delete-plan-'+label+'.json');raw=planfile.read_text();plan=json.loads(raw);plan_sha=hashlib.sha256(raw.encode()).hexdigest();script=(S/'remove-batch-remote.py').read_text();script_sha=hashlib.sha256(script.encode()).hexdigest();local_sha=hashlib.sha256(Path(__file__).read_bytes()).hexdigest();reviewed=False
if mode=='execute':
 approval=json.loads((S/('parent-reviewed-'+label+'.json')).read_text())
 if not approval.get('approved') or any(approval.get(k)!=v for k,v in [('plan_sha256',plan_sha),('remote_script_sha256',script_sha),('local_script_sha256',local_sha)]):raise RuntimeError('Exact parent plan/code approval mismatch')
 verified=json.loads((S/('verified-removal-'+label+'-verify.json')).read_text())
 if verified['plan_sha256']!=plan_sha or verified['remote_script_sha256']!=script_sha or verified['local_script_sha256']!=local_sha:raise RuntimeError('Completed verify-only receipt mismatch')
 reviewed=True

def run(a,timeout=180):
 p=subprocess.run(a,capture_output=True,timeout=timeout)
 if p.returncode:raise RuntimeError('Readback command failed exit '+str(p.returncode))
 return p.stdout

def archives_guard():
 out=[]
 for a in plan['archives']:
  repo=a['repository'];D=a['destination'];refs=a['required_refs'];d=json.loads(run(['gh','api','repos/'+repo]));ac=json.loads(run(['gh','api','repos/'+repo+'/actions/permissions']))
  if not d['private'] or d['full_name']!=repo or d['owner']['id']!=D['owner_id']:raise RuntimeError('Archive privacy/owner changed')
  if not D['existing_project_private'] and ac['enabled']:raise RuntimeError('New archive Actions enabled')
  observed={x.split()[1]:x.split()[0] for x in run(['git','ls-remote','https://github.com/'+repo+'.git',*refs]).decode().splitlines()}
  if any(observed.get(k)!=v for k,v in refs.items()):raise RuntimeError('Required archive refs differ')
  out.append({'at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'repository':repo,'private':True,'owner_id':d['owner']['id'],'actions_enabled':ac['enabled'],'required_refs':refs,'required_refs_exact':True})
 return out

def borrower_guard():
 checks=[]
 for binding in plan.get('borrower_proofs',[]):
  p=Path(binding['borrower_proof_path']);script=S/'check-metadata-borrowers.py'
  if not p.is_relative_to(S) or hashlib.sha256(p.read_bytes()).hexdigest()!=binding['borrower_proof_sha256'] or hashlib.sha256(script.read_bytes()).hexdigest()!=binding['borrower_script_sha256']:raise RuntimeError('Reviewed borrower proof/code changed')
  original=json.loads(p.read_text())
  if original.get('symlink_metadata'):raise RuntimeError('Reviewed borrower scope has unresolved metadata symlinks')
  run(['python3',str(script)])
  freshpath=S/'borrowers-agent-tools-config-one.json';fresh=json.loads(freshpath.read_text())
  if fresh.get('symlink_metadata') or fresh.get('symlink_metadata')!=original.get('symlink_metadata') or fresh['errors'] or fresh['external_borrowers'] or fresh['source_id']!=original['source_id'] or fresh['selected_roots']!=original['selected_roots'] or fresh['checked_common_roots']!=original['checked_common_roots'] or fresh['checked_gitfiles']!=original['checked_gitfiles']:raise RuntimeError('Fresh borrower check differs or finds an external borrower')
  if fresh['missing']!=original['missing']:raise RuntimeError('Borrower scan scope unexpectedly disappeared')
  checks.append({'source_id':fresh['source_id'],'receipt_sha256':hashlib.sha256(freshpath.read_bytes()).hexdigest(),'metadata_directories_seen':fresh['metadata_directories_seen'],'references':len(fresh['references']),'external_borrowers':[],'errors':[]})
 return checks

before=archives_guard();expected={x['verification_key']:x for r in plan['roots'] for x in r['files'] if x['kind']=='file' and not x.get('generated_proof_key')}
if len(expected)!=sum(x['kind']=='file' and not x.get('generated_proof_key') for r in plan['roots'] for x in r['files']):raise RuntimeError('Duplicate verification keys')
req={'mode':mode,'plan_text':raw,'plan_sha256':plan_sha,'parent_reviewed':reviewed};remote_receipts=[]
proc=subprocess.Popen(['ssh','-o','BatchMode=yes','-o','ConnectTimeout=10','odroidn2','ionice -c3 nice -n 10 python3 -c '+shlex.quote(script)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
def feed():
 try:proc.stdin.write((json.dumps(req)+'\n').encode());proc.stdin.flush()
 except BrokenPipeError:logging.error('Remote request rejected')
def report():
 for b in proc.stderr:
  line=b.decode(errors='replace').rstrip();logging.info('odroid %s',line)
  m=re.search(r'receipt=(/home/ultra/\.local/state/backup-worktree-cleanup-20261205/guarded-task-links/batch-(?:verify|execute)-[0-9TZ]+-[0-9]+-[0-9a-f]+\.json)',line)
  if m:remote_receipts.append(m.group(1))
writer=threading.Thread(target=feed);reader=threading.Thread(target=report);writer.start();reader.start();seen=set();verified=[]
try:
 with tarfile.open(fileobj=proc.stdout,mode='r|') as tf:
  for m in tf:
   if not m.isfile() or m.name not in expected or m.name in seen:raise RuntimeError('Unexpected readback member')
   seen.add(m.name);x=expected[m.name]
   if m.size!=x['bytes'] or m.mode!=x['mode']:raise RuntimeError('Readback header changed')
   h=hashlib.sha256();count=0
   with tf.extractfile(m) as f:
    while b:=f.read(1024*1024):h.update(b);count+=len(b)
   if count!=x['bytes'] or h.hexdigest()!=x['sha256']:raise RuntimeError('Readback bytes differ from published snapshot')
   verified.append({'key':m.name,'bytes':count,'sha256':h.hexdigest()})
 if seen!=set(expected):raise RuntimeError('Incomplete source readback')
 writer.join();borrowers=borrower_guard();after=archives_guard()
 local={'at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'mode':mode,'plan_sha256':plan_sha,'remote_script_sha256':script_sha,'local_script_sha256':local_sha,'archive_before_stream':before,'archive_immediately_before_ack':after,'verified_files':verified,'verified_bytes':sum(x['bytes'] for x in verified),'parent_reviewed':reviewed,'fresh_borrower_proofs':borrowers,'generated_file_bodies_read':0,'generated_entries_stat_verified':sum(bool(x.get('generated_proof_key')) for r in plan['roots'] for x in r['files'])}
 proc.stdin.write((('VERIFIED_DELETE ' if mode=='execute' else 'VERIFIED_ONLY ')+plan_sha+'\n').encode());proc.stdin.flush();proc.stdin.close();rc=proc.wait(timeout=300);reader.join()
 if rc:raise RuntimeError('Remote final guard or exact deletion failed; inspect partial receipt')
 if len(remote_receipts)!=1:raise RuntimeError('Unique remote completion receipt absent')
 remote=json.loads(run(['ssh','-o','BatchMode=yes','-o','ConnectTimeout=10','odroidn2','cat '+shlex.quote(remote_receipts[0])]))
 if remote['plan_sha256']!=plan_sha or remote['mode']!=mode:raise RuntimeError('Remote receipt identity mismatch')
 local['remote_receipt_path']=remote_receipts[0];local['remote_receipt']=remote;out=S/('verified-removal-'+label+'-'+mode+'.json')
 if out.exists() and mode=='execute':raise RuntimeError('Existing execution receipt must not be replaced')
 tmp=out.with_suffix('.tmp');tmp.write_text(json.dumps(local,indent=2)+'\n');tmp.replace(out);logging.info('complete receipt=%s files=%d bytes=%d removed=%d',out,len(verified),local['verified_bytes'],len(remote['removed']))
except BaseException:
 try:proc.stdin.close()
 except Exception:pass
 try:proc.wait(timeout=10)
 except subprocess.TimeoutExpired:proc.terminate()
 writer.join(timeout=10);reader.join(timeout=10)
 raise
