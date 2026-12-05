#!/usr/bin/env python3
"""Exact reviewed backup deletion with no-follow descriptors and Ubuntu byte acknowledgement."""
from __future__ import annotations
import os,sys,json,stat,tarfile,logging,datetime,atexit,hashlib,uuid,resource
from pathlib import Path
os.umask(0o077)
if os.uname().nodename!='odroidn2':raise RuntimeError('Host mismatch')
L=Path('/tmp/odroid-backup-cleanup-20261205');L.mkdir(mode=0o700,exist_ok=True)
if L.is_symlink() or stat.S_IMODE(L.stat().st_mode)!=0o700 or L.stat().st_uid!=os.getuid():raise RuntimeError('Private log directory mismatch')
stamp=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+str(os.getpid())+'-'+uuid.uuid4().hex[:12];log=L/('remove-batch-'+stamp+'.log');logging.basicConfig(level=logging.INFO,format='%(asctime)s %(message)s',handlers=[logging.FileHandler(log),logging.StreamHandler()]);logging.info('start log=%s',log);atexit.register(lambda:logging.info('complete log=%s',log));sys.excepthook=lambda t,v,tb:logging.error('failure %s %s',t.__name__,str(v)[:1200])
request=json.loads(sys.stdin.buffer.readline());raw=request.pop('plan_text');plan_sha=hashlib.sha256(raw.encode()).hexdigest();plan=json.loads(raw);del raw;mode=request['mode'];roots=plan['roots']
if plan_sha!=request['plan_sha256'] or mode not in ['preflight','verify','execute']:raise RuntimeError('Exact plan/mode mismatch')
def memory_guard(phase):
 rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss;logging.info('bounded memory phase=%s max_rss_kib=%d roots=%d',phase,rss,len(roots))
 if rss>196608:raise RuntimeError('Source packet exceeds 192MiB RSS before deletion')
memory_guard('parsed-plan')
if not roots or len({r['path'] for r in roots})!=len(roots):raise RuntimeError('Empty or duplicate root plan')
for r in roots:
 p=Path(r['path'])
 if not str(p).startswith(('/mnt/wd500/home-offload/','/mnt/wd500/mac-backups/')) or '..' in p.parts:raise RuntimeError('Outside known backup roots')
 protected=Path('/mnt/wd500/home-offload/.worktree-cleanup-private-retention-20261205')
 if p==protected or p.is_relative_to(protected) or protected.is_relative_to(p):raise RuntimeError('Protected opaque retention tree overlaps deletion scope')
 if any(p!=Path(other['path']) and p.is_relative_to(Path(other['path'])) for other in roots):raise RuntimeError('Overlapping deletion roots')
 if r['kind']=='copied-worktree-metadata':
  if r['path']!=r['mapping_proof']['physical_gitdir'] or p.parent!=Path(r['mapping_proof']['common_dir'])/'worktrees':raise RuntimeError('Copied metadata scope is not one exact worktree registration')
 elif r['kind']=='worktree-copy':
  if not any(x['relative']=='.git' and x['kind']=='file' for x in r['files']):raise RuntimeError('Worktree Git marker not explicitly preserved')
 else:raise RuntimeError('Unsupported root type')
 if r.get('opaque_retention_required') or r.get('pruned_generated_candidates'):raise RuntimeError('This reviewed protocol version does not remove opaque or omitted/generated paths')
def ss(st):return {'device':st.st_dev,'inode':st.st_ino,'mode':stat.S_IMODE(st.st_mode),'bytes':st.st_size,'mtime_ns':st.st_mtime_ns,'ctime_ns':st.st_ctime_ns,'uid':st.st_uid,'gid':st.st_gid,'nlink':st.st_nlink,'kind':'directory' if stat.S_ISDIR(st.st_mode) else 'file' if stat.S_ISREG(st.st_mode) else 'symlink' if stat.S_ISLNK(st.st_mode) else 'special'}

def chain(p):
 for q in [*reversed(p.parents),p]:
  st=q.lstat()
  if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):raise RuntimeError('Nonphysical ancestor '+str(q))
 return ss(p.lstat())

def under(t,r):return t.startswith('/') if r=='/' else t==r or t.startswith(r.rstrip('/')+'/')

def guard_owners():
 hits=[];unreadable=set();unreadable_maps=set();seen=0
 for pid in Path('/proc').iterdir():
  if not pid.name.isdigit() or int(pid.name)==os.getpid():continue
  seen+=1
  for q in [pid/'cwd',pid/'root',pid/'exe']:
   try:target=os.readlink(q)
   except FileNotFoundError:continue
   except PermissionError:unreadable.add(pid.name);continue
   if any(under(target,r['path']) for r in roots):hits.append({'pid':int(pid.name),'handle':q.name,'target':target})
  try:
   maps=(pid/'maps').read_text()
  except FileNotFoundError:maps=''
  except PermissionError:unreadable_maps.add(pid.name);maps=''
  for line in maps.splitlines():
   fields=line.split(maxsplit=5)
   if len(fields)!=6:continue
   target=fields[5].removesuffix(' (deleted)').replace('\\040',' ').replace('\\011','\t').replace('\\134','\\')
   if any(under(target,r['path']) for r in roots):hits.append({'pid':int(pid.name),'handle':'maps','target':target,'permissions':fields[1]})
  try:fds=list((pid/'fd').iterdir())
  except FileNotFoundError:continue
  except PermissionError:unreadable.add(pid.name);continue
  for q in fds:
   try:target=os.readlink(q)
   except (FileNotFoundError,PermissionError):continue
   if any(under(target.removesuffix(' (deleted)'),r['path']) for r in roots):hits.append({'pid':int(pid.name),'handle':'fd/'+q.name,'target':target})
 if hits:raise RuntimeError('Live process owns source paths: '+json.dumps(hits))
 return {'observed_processes':seen,'target_owners':hits,'unreadable_process_ids':sorted(unreadable,key=int),'unreadable_maps_process_ids':sorted(unreadable_maps,key=int)}

def mount_guard():
 text=Path('/proc/self/mountinfo').read_text();relevant=[];mounts=[];source_subtrees=[]
 def decode(v):return v.replace('\\040',' ').replace('\\011','\t').replace('\\134','\\')
 for l in text.splitlines():
  parts=l.split();m={'id':parts[0],'device':parts[2],'root':decode(parts[3]),'point':decode(parts[4]),'line':l};mounts.append(m)
  if any(under(m['point'],r['path']) for r in roots):raise RuntimeError('Mount at/below source '+m['point'])
  if m['point'] in ['/','/mnt','/mnt/wd500']:relevant.append(l)
 for r in roots:
  covering=[m for m in mounts if under(r['path'],m['point'])]
  if not covering:raise RuntimeError('No covering mount for source')
  base=max(covering,key=lambda m:len(m['point']))
  device=str(os.major(r['signature']['device']))+':'+str(os.minor(r['signature']['device']))
  if base['device']!=device:raise RuntimeError('Covering mount device mismatch')
  fs_path=str(Path(base['root'])/Path(r['path']).relative_to(base['point']));source_subtrees.append({'path':r['path'],'filesystem_path':fs_path,'device':device,'covering_mount_id':base['id']})
  for m in mounts:
   if m['id']==base['id'] or m['device']!=device:continue
   if under(fs_path,m['root']) or under(m['root'],fs_path):raise RuntimeError('Another mount exposes source filesystem subtree: '+m['point']+' root='+m['root'])
 return {'mountinfo':text,'covering_mount_lines':relevant,'source_filesystem_subtrees':source_subtrees}

def open_dirs(path):
 p=Path(path)
 if not p.is_absolute() or '..' in p.parts:raise RuntimeError('Unsafe directory path')
 fd=os.open('/',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
 try:
  for part in p.parts[1:]:
   nxt=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);os.close(fd);fd=nxt
  return fd
 except BaseException:os.close(fd);raise

def entry_parent(rootfd,relative):
 parts=Path(relative).parts
 if not parts or Path(relative).is_absolute() or '..' in parts:raise RuntimeError('Unsafe relative path')
 fd=os.dup(rootfd)
 try:
  for part in parts[:-1]:
   nxt=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);os.close(fd);fd=nxt
  return fd,parts[-1]
 except BaseException:os.close(fd);raise

FILE_KEYS=('device','inode','mode','bytes','mtime_ns','ctime_ns','uid','gid','nlink')
DIR_KEYS=('device','inode','mode','mtime_ns','ctime_ns','uid','gid')
def eq(now,expected,keys):return all(k not in expected or now[k]==expected[k] for k in keys)
def validate(r):
 rootfd=open_dirs(r['path']);expected={x['relative']:x for x in r['files']};dirs={x['relative']:x for x in r['directories']};seen=set();seen_dirs=set()
 try:
  sig=ss(os.fstat(rootfd))
  if sig['device']!=2081 or not eq(sig,r['signature'],DIR_KEYS):raise RuntimeError('Root identity changed '+r['path'])
  def walk(fd,prefix=''):
   for name in os.listdir(fd):
    rel=prefix+name;now=ss(os.stat(name,dir_fd=fd,follow_symlinks=False))
    if now['kind']=='directory':
     d=dirs.get(rel)
     if d is None or not eq(now,d,DIR_KEYS):raise RuntimeError('Unexpected/changed directory '+r['path']+'/'+rel)
     seen_dirs.add(rel);child=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
     try:
      if not eq(ss(os.fstat(child)),d,DIR_KEYS):raise RuntimeError('Directory changed during opening')
      walk(child,rel+'/')
     finally:os.close(child)
    else:
     x=expected.get(rel)
     if x is None or now['kind']!=x['kind'] or not eq(now,x,FILE_KEYS):raise RuntimeError('Unexpected/changed file '+r['path']+'/'+rel)
     if now['kind']=='symlink' and os.readlink(name,dir_fd=fd)!=x['target']:raise RuntimeError('Symlink target changed')
     if now['kind'] not in ['file','symlink']:raise RuntimeError('Special entry unsupported')
     seen.add(rel)
  walk(rootfd)
  if seen!=set(expected) or seen_dirs!=set(dirs):raise RuntimeError('Complete file/directory inventory changed '+r['path'])
  return {'path':r['path'],'signature':sig,'regular_files':sum(x['kind']=='file' for x in expected.values()),'symlinks':sum(x['kind']=='symlink' for x in expected.values()),'directories':len(dirs)}
 finally:os.close(rootfd)

GEN_STAT_KEYS=('device','inode','mode','bytes','mtime_ns','ctime_ns','uid','gid','nlink','kind')
def gen_normalized(x,relative):
 original={**x,**x.get('preservation_inode_state',{})}
 return {'relative':relative,**{k:original[k] for k in GEN_STAT_KEYS},**({'target':x['target']} if x['kind']=='symlink' else {})}
def gen_digest(rows):return hashlib.sha256(json.dumps(sorted(rows,key=lambda x:x['relative']),sort_keys=True,separators=(',',':')).encode()).hexdigest()

def read_private_receipt(path,expected_sha):
 p=Path(path)
 if p.parent!=Path('/home/ultra/.local/state/backup-worktree-cleanup-20261205/guarded-task-links') or p.suffix!='.json':raise RuntimeError('Prior native receipt outside exact private state directory')
 fd=open_dirs(p.parent)
 try:
  with os.fdopen(os.open(p.name,os.O_RDONLY|os.O_NOFOLLOW,dir_fd=fd),'rb') as f:
   before=ss(os.fstat(f.fileno()))
   if before['kind']!='file' or before['uid']!=os.getuid() or before['mode']!=0o600:raise RuntimeError('Prior native receipt owner/type/privacy changed')
   data=f.read()
   if before!=ss(os.fstat(f.fileno())):raise RuntimeError('Prior native receipt changed during read')
 finally:os.close(fd)
 if hashlib.sha256(data).hexdigest()!=expected_sha:raise RuntimeError('Prior native receipt SHA changed')
 return json.loads(data)

def prior_inode_guard():
 ledgers={};checked=[]
 for dep in plan.get('prior_inode_ledgers',[]):
  if dep['key'] in ledgers:raise RuntimeError('Duplicate prior inode ledger')
  archives=[a for a in plan['archives'] if a['project']==dep['project'] and a['repository']==dep['repository']]
  if len(archives)!=1 or archives[0]['required_refs'].get(dep['publication_ref'])!=dep['publication_sha']:raise RuntimeError('Prior inode ledger is not bound to an exact required private publication ref')
  receipt=read_private_receipt(dep['remote_receipt_path'],dep['remote_receipt_sha256'])
  if receipt['mode']!='execute' or receipt['plan_sha256']!=dep['key'] or not receipt.get('finished_at') or [x['path'] for x in receipt['removed']]!=dep['removed_roots']:raise RuntimeError('Prior deletion receipt is incomplete')
  for oldpath in dep['removed_roots']:
   if any(under(oldpath,r['path']) or under(r['path'],oldpath) for r in roots):raise RuntimeError('Prior removed roots overlap current roots')
   parentfd=open_dirs(Path(oldpath).parent)
   try:
    try:os.stat(Path(oldpath).name,dir_fd=parentfd,follow_symlinks=False)
    except FileNotFoundError:pass
    else:raise RuntimeError('Previously removed source root reappeared')
   finally:os.close(parentfd)
  ledger={}
  for u in receipt[dep['receipt_update_field']]:
   before=u['initial_signature'];paths=u['removed_paths'];count=u['removed_links_by_this_batch'];identity=(u['device'],u['inode'])
   if identity in ledger or not eq(before,u,('device','inode','mode','bytes','mtime_ns','uid','gid','kind')) or before['nlink']-u['nlink']!=count or count!=len(paths) or len(set(paths))!=count or count<1 or any(not Path(p).is_absolute() or not any(under(p,r) for r in dep['removed_roots']) for p in paths):raise RuntimeError('Prior inode transition has unrelated changes or unbound removed names')
   ledger[identity]=u
  ledgers[dep['key']]=ledger;checked.append({'key':dep['key'],'remote_receipt_sha256':dep['remote_receipt_sha256'],'publication_ref':dep['publication_ref'],'publication_sha':dep['publication_sha'],'removed_roots_absent':True,'inode_rows':len(ledger)})
 changed=0
 for r in roots:
  for x in r['files']:
   keys=x.get('prior_inode_ledger_keys',[]);original=x.get('preservation_inode_state')
   if not keys and original is None:continue
   if not x.get('generated_proof_key') or not keys or len(set(keys))!=len(keys) or set(original or {})!={'ctime_ns','nlink'}:raise RuntimeError('Unbound original inode-state overlay')
   state={k:x[k] for k in GEN_STAT_KEYS};state.update(original)
   for key in keys:
    u=ledgers.get(key,{}).get((x['device'],x['inode']))
    if u is None or not eq(state,u['initial_signature'],GEN_STAT_KEYS):raise RuntimeError('Prior inode transition does not start at exact preserved signature')
    state={k:u[k] for k in GEN_STAT_KEYS}
   if not eq(state,x,GEN_STAT_KEYS):raise RuntimeError('Current plan differs from exact prior inode transition result')
   changed+=1
 return {'ledgers':checked,'generated_entries_with_exact_prior_transitions':changed,'no_unrelated_stat_waiver':True}

def retention_parent_guard():
 checked=[]
 for r in roots:
  seen_parents=set()
  for t in r.get('retention_parent_transitions',[]):
   parent=Path(t['parent_path'])
   if str(parent) in seen_parents or not parent.is_relative_to(Path(r['path'])):raise RuntimeError('Repeated/out-of-scope parent transition')
   seen_parents.add(str(parent));parts=t.get('moves')
   if parts is None:parts=[{'source':t['source'],'destination':t['destination'],'source_parent_before':t['before'],'source_parent_after':t['after'],'retention_receipt_sha256':t['retention_receipt_sha256']}]
   if not parts or not eq(t['before'],t['original_parent_signature'],GEN_STAT_KEYS):raise RuntimeError('Opaque parent chain initial state changed')
   expected_deps=[d for d in plan.get('retention_dependencies',[]) if d['source_id']==r['source_id'] and str(Path(d['source']).parent)==str(parent)]
   if {(d['source'],d['destination'],d['retention_receipt_sha256']) for d in expected_deps}!={(d['source'],d['destination'],d['retention_receipt_sha256']) for d in parts} or len(expected_deps)!=len(parts):raise RuntimeError('Opaque parent chain omits or duplicates an acknowledged move')
   current=t['before']
   for index,part in enumerate(parts,1):
    deps=[d for d in expected_deps if d['source']==part['source'] and d['destination']==part['destination'] and d['retention_receipt_sha256']==part['retention_receipt_sha256']]
    before=part['source_parent_before'];after=part['source_parent_after']
    if len(deps)!=1 or deps[0].get('source_parent_before')!=before or deps[0].get('source_parent_after')!=after or str(Path(part['source']).parent)!=str(parent):raise RuntimeError('Parent transition is not the exact opaque receipt')
    if len(parts)>1 and deps[0].get('source_parent_chain_index')!=index:raise RuntimeError('Opaque parent chain order changed')
    if set(GEN_STAT_KEYS)-set(before) or set(GEN_STAT_KEYS)-set(after) or not eq(current,before,GEN_STAT_KEYS) or not eq(before,after,('device','inode','mode','uid','gid','kind','nlink')):raise RuntimeError('Opaque parent chain has an unexplained mutation')
    current=after
   if not eq(current,t['after'],GEN_STAT_KEYS):raise RuntimeError('Opaque parent chain final state changed')
   rel=str(parent.relative_to(r['path']));expected=r['signature'] if rel=='.' else next((d for d in r['directories'] if d['relative']==rel),None)
   if expected is None or not eq(expected,current,GEN_STAT_KEYS):raise RuntimeError('Current planned parent differs from exact rename chain')
   checked.append({'parent_path':str(parent),'moves':len(parts),'retention_receipt_sha256':t['retention_receipt_sha256'],'initial_signature':t['before'],'final_signature':current})
 return checked

def generated_guard():
 def group_digest(entries,relative):
  h=hashlib.sha256();h.update(b'[');prefix=relative+'/'
  for i,x in enumerate(sorted(entries,key=lambda x:x['relative'])):
   if i:h.update(b',')
   rel='' if x['relative']==relative else x['relative'][len(prefix):]
   h.update(json.dumps(gen_normalized(x,rel),sort_keys=True,separators=(',',':')).encode())
  h.update(b']');return h.hexdigest()
 out=[]
 for r in roots:
  proofs={p['key']:p for p in r.get('generated_proofs',[])}
  if len(proofs)!=len(r.get('generated_proofs',[])):raise RuntimeError('Duplicate generated provenance key')
  by_relative={};file_groups={key:[] for key in proofs};directory_groups={key:[] for key in proofs}
  for key,p in proofs.items():
   rel=Path(p['relative'])
   if rel.is_absolute() or '..' in rel.parts or not rel.parts or str(rel)!=p['relative'] or p['source_id']!=r['source_id'] or str(Path(r['path'])/rel)!=p['path']:raise RuntimeError('Generated root identity mismatch')
   if p['relative'] in by_relative:raise RuntimeError('Duplicate generated root path')
   if any(p['relative'].startswith(old+'/') or old.startswith(p['relative']+'/') for old in by_relative):raise RuntimeError('Overlapping generated roots are unsupported')
   by_relative[p['relative']]=key
   if p['kind'] not in ['node_modules','__pycache__','.nx','mypy-sqlite-shard-cache'] or p['disposition'] not in ['generated-regenerable-proposal','generated-provenance-with-preexisting-index-gap-proposal'] or not p['no_generated_file_body_read_required']:raise RuntimeError('Unreviewed generated classification')
   if p['kind']=='mypy-sqlite-shard-cache' and (p.get('approved_proposal_sha256')!='5681d0a06c35a4d241a136a714fe0ce1ae262740bde7244d74e369b1257f8e58' or p['file_count']!=16 or p['directory_count']!=1):raise RuntimeError('Unreviewed exact mypy shard scope')
  def owner(relative):
   candidate=relative
   while candidate:
    if candidate in by_relative:return by_relative[candidate]
    candidate=candidate.rpartition('/')[0]
   return None
  for x in r['files']:
   key=owner(x['relative']);declared=x.get('generated_proof_key') or None
   if key!=declared:raise RuntimeError('File generated-root membership differs from exact declared proof')
   if key is not None:file_groups[key].append(x)
  for x in r['directories']:
   key=owner(x['relative'])
   if key is not None:directory_groups[key].append(x)
  for key,p in proofs.items():
   prefix=p['relative']+'/';fs=file_groups[key];ds=directory_groups[key]
   if p['kind']=='mypy-sqlite-shard-cache' and ({x['relative'][len(prefix):] for x in fs}!={'cache.'+str(i)+'.db' for i in range(16)} or any(x['kind']!='file' for x in fs)):raise RuntimeError('Mypy shard names or types changed')
   if len(fs)!=p['file_count'] or len(ds)!=p['directory_count'] or group_digest(fs,p['relative'])!=p['files_metadata_sha256'] or group_digest(ds,p['relative'])!=p['directories_metadata_sha256']:raise RuntimeError('Generated metadata inventory differs from immutable provenance')
   out.append({'key':key,'path':p['path'],'file_count':len(fs),'directory_count':len(ds),'inventory_sha256':p['inventory_sha256'],'publication':p['publication'],'no_generated_file_body_read':True,'preexisting_index_metadata_gap':p['preexisting_index_metadata_gap']})
 return out



def unlink_exact_file(rootfd,x,inode_updates,singleton_counts=None,root_path=None):
 fd,name=entry_parent(rootfd,x['relative']);held=None
 try:
  identity=(x['device'],x['inode']);track=bool(x.get('generated_proof_key')) or x['nlink']>1;expected=inode_updates.get(identity,x) if track else x;now=ss(os.stat(name,dir_fd=fd,follow_symlinks=False))
  if now['kind']!=x['kind'] or not eq(now,expected,FILE_KEYS):raise RuntimeError('File changed immediately before unlink')
  if now['kind']=='symlink' and os.readlink(name,dir_fd=fd)!=x['target']:raise RuntimeError('Symlink changed before unlink')
  if track:
   held=os.open(name,os.O_PATH|os.O_NOFOLLOW,dir_fd=fd)
   if not eq(ss(os.fstat(held)),expected,FILE_KEYS):raise RuntimeError('Preserved/generated inode changed while held')
  os.unlink(name,dir_fd=fd)
  if held is not None:
   after=ss(os.fstat(held))
   if after['kind']!=now['kind'] or not eq(after,now,('device','inode','mode','bytes','mtime_ns','uid','gid')) or after['nlink']!=now['nlink']-1:raise RuntimeError('Unexpected preserved/generated inode change after our unlink')
   if singleton_counts is not None and x['nlink']==1 and identity not in inode_updates:
    if not x.get('generated_proof_key') or after['nlink']!=0 or not root_path:raise RuntimeError('Invalid dead-singleton transition')
    singleton_counts[root_path]=singleton_counts.get(root_path,0)+1
    return
   previous=inode_updates.get(identity,{})
   after['preservation_class']='generated' if x.get('generated_proof_key') else 'byte-verified-source'
   after['initial_signature']=previous.get('initial_signature',now)
   after['removed_paths']=[*previous.get('removed_paths',[]),x.get('path',x['relative'])]
   after['removed_links_by_this_batch']=previous.get('removed_links_by_this_batch',0)+1
   inode_updates[identity]=after
 finally:
  if held is not None:os.close(held)
  os.close(fd)

def retention_guard():
 out=[]
 for dep in plan.get('retention_dependencies',[]):
  dest=Path(dep['destination']);protected=Path(dep['retention_root'])
  if protected!=Path('/mnt/wd500/home-offload/.worktree-cleanup-private-retention-20261205') or not dest.is_relative_to(protected):raise RuntimeError('Unexpected retained file location')
  if not any(Path(dep['source']).is_relative_to(Path(r['path'])) for r in roots):raise RuntimeError('Retention dependency outside deletion roots')
  receipt_path=Path(dep['retention_receipt_path']);fd=open_dirs(receipt_path.parent);name=receipt_path.name
  try:
   with os.fdopen(os.open(name,os.O_RDONLY|os.O_NOFOLLOW,dir_fd=fd),'rb') as f:data=f.read()
  finally:os.close(fd)
  if hashlib.sha256(data).hexdigest()!=dep['retention_receipt_sha256']:raise RuntimeError('Opaque retention receipt changed')
  receipt=json.loads(data)
  if receipt['manifest_sha256']!=dep['retention_manifest_sha256'] or not receipt['no_file_data_read'] or not any(m['source']==dep['source'] and m['destination']==dep['destination'] and m['after']==dep['after'] and all(k not in dep or m.get(k)==dep[k] for k in ['source_parent_before','source_parent_after']) for m in receipt['moved']):raise RuntimeError('Opaque move was not proved by receipt')
  cur=Path('/');fd=os.open('/',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
  try:
   for part in dest.parent.parts[1:]:
    cur=cur/part;nxt=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);os.close(fd);fd=nxt;st=ss(os.fstat(fd))
    if cur.is_relative_to(protected) and (st['uid']!=os.getuid() or st['mode']!=0o700 or st['device']!=2081):raise RuntimeError('Retained file parent privacy changed')
    if cur==protected and not eq(st,dep['retention_root_signature'],('device','inode','mode','uid','gid')):raise RuntimeError('Protected retention root identity changed')
   after=ss(os.stat(dest.name,dir_fd=fd,follow_symlinks=False))
   if after['kind']!='file' or not eq(after,dep['after'],FILE_KEYS):raise RuntimeError('Retained opaque inode changed')
  finally:os.close(fd)
  source=Path(dep['source']);fd=open_dirs(source.parent)
  try:
   try:os.stat(source.name,dir_fd=fd,follow_symlinks=False)
   except FileNotFoundError:pass
   else:raise RuntimeError('Original opaque source name reappeared')
  finally:os.close(fd)
  out.append({'source':dep['source'],'destination':dep['destination'],'after':after,'retention_receipt_sha256':dep['retention_receipt_sha256'],'no_file_data_read':True})
 return out

def original_common_guard():
 out=[];seen=set()
 for dep in plan.get('retained_original_common_stores',[]):
  p=Path(dep['path'])
  bare=dep.get('physical_kind')=='bare-common-store' and dep['project']=='conloca' and str(p)=='/mnt/wd500/home-offload/Documents/Codex/2026-10-07/task-3/repo.git' and dep.get('scope_proof_sha256')=='625ef7a7d45efe1d8a7718d78e48fb90c2bc35f1af9df6310dcbd7740b4abf2d'
  if str(p) in seen or not p.is_absolute() or '..' in p.parts or (p.name!='.git' and not bare) or not str(p).startswith(('/mnt/wd500/home-offload/','/mnt/wd500/mac-backups/')):raise RuntimeError('Invalid retained original common-store path')
  seen.add(str(p))
  if not dep['source_ids'] or not set(dep['source_ids']).issubset({r['source_id'] for r in roots if r['project']==dep['project']}):raise RuntimeError('Retained common-store source identity mismatch')
  fd=open_dirs(p)
  try:now=ss(os.fstat(fd))
  finally:os.close(fd)
  if now['kind']!='directory' or now['device']!=2081 or now['uid']!=os.getuid() or not eq(now,dep['signature'],DIR_KEYS):raise RuntimeError('Retained original full Git store identity changed')
  out.append({**dep,'observed_signature':now,'no_store_content_read':True,'retained_outside_deletion_roots':True})
 return out

prior_inodes=prior_inode_guard();parent_transitions=retention_parent_guard();generated=generated_guard();commons=original_common_guard();retained=retention_guard();owners=guard_owners();mounts=mount_guard();checked=[validate(r) for r in roots]
memory_guard('before-source-stream')
if mode=='preflight':
 print(json.dumps({'at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'plan_sha256':plan_sha,'roots':checked,'owners':owners,'mounts':mounts,'retained_original_common_stores_verified':commons,'generated_metadata_verified':generated,'prior_inode_transitions_verified':prior_inodes,'retention_parent_transitions_verified':parent_transitions,'generated_file_bodies_read':0,'log':str(log)}));sys.exit(0)
with tarfile.open(fileobj=sys.stdout.buffer,mode='w|',format=tarfile.PAX_FORMAT) as tf:
 for r in roots:
  rootfd=open_dirs(r['path'])
  try:
   for x in r['files']:
    if x['kind']!='file' or x.get('generated_proof_key'):continue
    fd,name=entry_parent(rootfd,x['relative'])
    try:
     with os.fdopen(os.open(name,os.O_RDONLY|os.O_NOFOLLOW,dir_fd=fd),'rb') as f:
      before=ss(os.fstat(f.fileno()))
      if before['kind']!='file' or not eq(before,x,FILE_KEYS):raise RuntimeError('Changed file before readback')
      m=tarfile.TarInfo(x['verification_key']);m.size=x['bytes'];m.mode=x['mode'];tf.addfile(m,f)
      if before!=ss(os.fstat(f.fileno())):raise RuntimeError('File changed during readback')
    finally:os.close(fd)
  finally:os.close(rootfd)
sys.stdout.buffer.flush();logging.info('source byte stream complete; awaiting archive+byte proof')
ack=sys.stdin.buffer.readline().decode().strip()
if ack!=(('VERIFIED_DELETE ' if mode=='execute' else 'VERIFIED_ONLY ')+plan_sha):raise RuntimeError('Required Ubuntu acknowledgement absent')
if mode=='execute' and not request.get('parent_reviewed'):raise RuntimeError('Exact parent review absent')
prior_inodes=prior_inode_guard();parent_transitions=retention_parent_guard();generated=generated_guard();commons=original_common_guard();retained=retention_guard();owners=guard_owners();mounts=mount_guard();checked=[validate(r) for r in roots]
memory_guard('after-source-stream-before-deletion')
state=Path('/home/ultra/.local/state/backup-worktree-cleanup-20261205/guarded-task-links');chain(state.parent);state.mkdir(mode=0o700,exist_ok=True)
if state.is_symlink() or state.stat().st_uid!=os.getuid() or stat.S_IMODE(state.stat().st_mode)!=0o700:raise RuntimeError('Receipt directory privacy changed')
rp=state/('batch-'+mode+'-'+stamp+'.json');inode_updates={};singleton_counts={};receipt={'at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'mode':mode,'plan_sha256':plan_sha,'archives':plan['archives'],'roots_before':checked,'owners_before':owners,'mounts_before':mounts,'removed':[],'retention_verified':retained,'retained_original_common_stores_verified':commons,'generated_metadata_verified':generated,'prior_inode_transitions_verified':prior_inodes,'retention_parent_transitions_verified':parent_transitions,'generated_file_bodies_read':0,'log':str(log)}
def save():
 receipt['inode_unlink_updates']=[inode_updates[k] for k in sorted(inode_updates)]
 receipt['dead_generated_singletons_verified']=[{'root':p,'count':n,'condition':'Plan nlink1; held descriptor matches before unlink; post-unlink nlink0 and stable identity/mode/size/mtime. Full literal paths and before signatures remain in exact immutable plan.'} for p,n in sorted(singleton_counts.items())]
 receipt['peak_rss_kib']=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
 tmp=rp.with_suffix('.tmp');tmp.write_text(json.dumps(receipt,indent=2)+'\n');os.chmod(tmp,0o600);tmp.replace(rp)
save();atexit.register(save)
if mode=='execute':
 for r in roots:
  p=Path(r['path']);parentfd=open_dirs(p.parent);rootfd=os.open(p.name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parentfd)
  try:
   if not eq(ss(os.fstat(rootfd)),r['signature'],DIR_KEYS):raise RuntimeError('Root changed immediately before removal')
   for x in r['files']:
    absolute=str(p/x['relative'])
    if x.get('path',absolute)!=absolute:raise RuntimeError('Inode ledger path does not match exact root/relative entry')
    unlink_exact_file(rootfd,{**x,'path':absolute},inode_updates,singleton_counts,str(p))
   expected_singletons=sum(bool(x.get('generated_proof_key')) and x['nlink']==1 for x in r['files'])
   if singleton_counts.get(str(p),0)!=expected_singletons:raise RuntimeError('Dead generated singleton count does not match literal root plan')
   for d in sorted(r['directories'],key=lambda x:len(Path(x['relative']).parts),reverse=True):
    fd,name=entry_parent(rootfd,d['relative'])
    try:
     now=ss(os.stat(name,dir_fd=fd,follow_symlinks=False))
     if now['kind']!='directory' or not eq(now,d,('device','inode','mode','uid','gid')):raise RuntimeError('Directory replaced before rmdir')
     os.rmdir(name,dir_fd=fd)
    finally:os.close(fd)
   os.close(rootfd);rootfd=None
   if not eq(ss(os.stat(p.name,dir_fd=parentfd,follow_symlinks=False)),r['signature'],('device','inode','mode','uid','gid')):raise RuntimeError('Root replaced before rmdir')
   os.rmdir(p.name,dir_fd=parentfd);os.fsync(parentfd)
  finally:
   if rootfd is not None:os.close(rootfd)
   os.close(parentfd)
  if p.exists() or p.is_symlink():raise RuntimeError('Root remains after removal')
  receipt['removed'].append({'path':str(p),'source_id':r['source_id'],'source_inode':r['signature']['inode'],'files':len(r['files']),'generated_entries':sum(bool(x.get('generated_proof_key')) for x in r['files']),'directories':len(r['directories']),'completed_at':datetime.datetime.now(datetime.timezone.utc).isoformat()});save();logging.info('removed path=%s files=%d',p,len(r['files']))
receipt['finished_at']=datetime.datetime.now(datetime.timezone.utc).isoformat();save();logging.info('receipt=%s removed=%d',rp,len(receipt['removed']))
