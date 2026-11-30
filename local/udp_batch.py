#!/usr/bin/env python3
"""Paired local UDP CPU/GB; native load verifies every sequence, payload and header.
Warm the actual sockets, sample proxy CPU, then release GO. No warmup bytes or ticks in results.
This measures proxy process CPU on loopback, not full kernel/NIC cost.
"""
import argparse, hashlib, json, os, pathlib, socket, subprocess, tempfile, time
from native_config import write

def port(kind=socket.SOCK_STREAM):
    with socket.socket(type=kind) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]

def cpu(pid):
    fields=pathlib.Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].split()
    return int(fields[11])+int(fields[12])

def ready(proc):
    line=proc.stdout.readline().strip()
    if line!='READY': raise RuntimeError(f'not ready: {line}; status={proc.poll()}')

def run(binary, helper, clients, count, batch, offload, folder, label):
    target=port(socket.SOCK_DGRAM); proxy=port()
    config=write(binary,folder/'config',
        {'log':{'level':'error'},'inbounds':[{'type':'socks','listen':'127.0.0.1','listen_port':proxy}], 'outbounds':[{'type':'direct','tag':'direct'}],'route':{'final':'direct'}},
        {'log':{'level':'error'},'inbounds':{'in':{'socks':{'listen':f'127.0.0.1:{proxy}'}}},'outbounds':{'direct':{'direct':None}},'route':{'final':{'outbound':'direct'}}})
    env=dict(os.environ,OURS_UDP_BATCH_SIZE=str(batch),OURS_UDP_OFFLOAD=str(offload))
    jobs=[]
    try:
        echo=subprocess.Popen(['taskset','-c',str(os.cpu_count()-1),helper,'echo',f'127.0.0.1:{target}'],stdout=subprocess.PIPE,text=True);jobs.append(echo);ready(echo)
        with (folder/f'{label}.log').open('w') as log:
            server=subprocess.Popen(['taskset','-c','0-3',binary,'run','-c',str(config)],env=env,stdout=log,stderr=log);jobs.append(server)
            for _ in range(100):
                if server.poll() is not None: raise RuntimeError('proxy exited')
                try:
                    with socket.create_connection(('127.0.0.1',proxy),timeout=.1): break
                except OSError: time.sleep(.02)
            load=subprocess.Popen(['taskset','-c','4-11',helper,'client',f'127.0.0.1:{proxy}',f'127.0.0.1:{target}',str(clients),str(count//clients),'1200','16'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True);jobs.append(load)
            ready(load)
            begin=cpu(server.pid);start=time.monotonic_ns()
            load.stdin.write('GO\n');load.stdin.flush()
            result=json.loads(load.stdout.readline());end=time.monotonic_ns();ticks=cpu(server.pid)-begin
            if load.wait(timeout=5)!=0: raise RuntimeError('load failed')
            if result['packets']!=clients*(count//clients) or result['bytes_each_way']!=result['packets']*1200: raise RuntimeError('incomplete load')
            result.update(binary=str(binary),batch=batch,offload=offload,label=label,cpu_ticks=ticks,hz=os.sysconf('SC_CLK_TCK'),measurement_ns=end-start)
            result['cpu_seconds']=ticks/result['hz'];result['cpu_s_per_gb_each_way']=result['cpu_seconds']/(result['bytes_each_way']/1e9)
            if ticks<20: raise RuntimeError('CPU window too short')
            return result
    finally:
        for job in reversed(jobs):
            if job.poll() is None: job.terminate()
            try:job.wait(timeout=3)
            except subprocess.TimeoutExpired:job.kill();job.wait()

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--baseline',required=True);ap.add_argument('--candidate');ap.add_argument('--helper',required=True);ap.add_argument('--out',required=True);ap.add_argument('--packets',type=int,default=500000);ap.add_argument('--runs',type=int,default=3);ap.add_argument('--clients',nargs='+',type=int,default=[1,8]);args=ap.parse_args()
    folder=pathlib.Path(args.out);folder.mkdir(parents=True,exist_ok=True)
    variants=[('baseline',args.baseline,1,0)]
    if args.candidate:variants += [('batch16',args.candidate,16,0),('offload16',args.candidate,16,1)]
    manifest={'binaries':{p:hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest() for _,p,_,_ in variants},'packets':args.packets,'runs':args.runs,'clients':args.clients,'method':'loopback proxy process CPU only; exact same-flow warmup barrier; every datagram verified; CPU/GB denominator is bytes in one direction, both directions carry equal bytes'}
    (folder/'environment.json').write_text(json.dumps(manifest,indent=2))
    for clients in args.clients:
        for repeat in range(args.runs):
            for label,binary,batch,offload in (variants if repeat%2==0 else list(reversed(variants))):
                row=run(binary,args.helper,clients,args.packets,batch,offload,folder,f'{label}-{clients}-{repeat}')
                with (folder/'results.jsonl').open('a') as out:out.write(json.dumps(row)+'\n')
                print(json.dumps(row),flush=True)
if __name__=='__main__':main()
