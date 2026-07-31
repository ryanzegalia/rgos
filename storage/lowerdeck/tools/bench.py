import time,os,glob,sys,re,statistics as st,subprocess
DUR=float(sys.argv[1]) if len(sys.argv)>1 else 25.0
LABEL=sys.argv[2] if len(sys.argv)>2 else "run"
GPU="/sys/class/devfreq/fde60000.gpu"
def rd(p):
    try: return open(p).read().strip()
    except Exception: return None
gmax=int(rd(GPU+"/max_freq") or 0)
def cpus():
    d={}
    for ln in open("/proc/stat"):
        if ln[:3]=="cpu" and len(ln)>3 and ln[3].isdigit():
            f=ln.split(); v=list(map(int,f[1:8])); d[f[0]]=(v[3]+v[4],sum(v))
    return d
zones=sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp"))
freqs=sorted(glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq"))
def emu():
    for n in ("dolphin-emu","azahar","ppsspp","drastic","retroarch","mupen64plus"):
        if subprocess.run(["pgrep","-f",n],capture_output=True,text=True).stdout.strip(): return n
    return "?"
socks=glob.glob("/var/run/*/sway-ipc.*.sock")+glob.glob("/run/user/*/sway-ipc.*.sock")
sock=socks[0] if socks else None
def title():
    if not sock: return None
    try:
        out=subprocess.run(["swaymsg","-s",sock,"-t","get_tree","-r"],capture_output=True,text=True).stdout
        m=re.findall(r'"name":\s*"([^"]*(?:FPS|Speed|fps)[^"]*)"',out)
        return m[-1] if m else None
    except Exception: return None
def parse(t):
    if not t: return (None,None)
    f=re.search(r'([\d.]+)\s*FPS',t,re.I); s=re.search(r'Speed[:\s]*([\d.]+)\s*%',t,re.I)
    return (float(f.group(1)) if f else None, float(s.group(1)) if s else None)
# Vulkan-accurate FPS from the rgos_fps loader layer (writes "FPS:NN.N" ~1/s for azahar).
# Preferred over title-parse: azahar exposes no title FPS. Staleness-guarded (ignore if >3s old).
def fpsfile():
    p="/tmp/azahar_fps"
    try:
        if time.time()-os.path.getmtime(p)>3: return None
        m=re.search(r'([\d.]+)',open(p).read()); return float(m.group(1)) if m else None
    except Exception: return None
S=[]; titles=[]; ffs=[]; prev=cpus(); t0=time.time()
while time.time()-t0<DUR:
    time.sleep(0.5); cur=cpus(); cb={}
    for k in cur:
        i0,t_0=prev[k]; i1,t_1=cur[k]; dt=t_1-t_0
        cb[k]=100*(1-(i1-i0)/dt) if dt>0 else 0
    prev=cur
    S.append((cb,[int(rd(z) or 0)/1000. for z in zones],[int(rd(f) or 0)//1000 for f in freqs],int(rd(GPU+"/cur_freq") or 0)))
    t=title()
    if t: titles.append(t)
    ff=fpsfile()
    if ff is not None: ffs.append(ff)
def m(xs):
    xs=[x for x in xs if x is not None]; return round(st.mean(xs),1) if xs else None
keys=sorted(S[0][0].keys())
# FPS: layer file wins (Vulkan-accurate); fall back to title-parse for cores that title their FPS
fps=ffs if ffs else [p for p in (parse(t)[0] for t in titles) if p]
spd=[p for p in (parse(t)[1] for t in titles) if p]
gfm=m([s[3] for s in S]); mt=round(max(max(s[1]) for s in S),1) if zones else None
avgcpu=m([sum(s[0].values())/len(s[0]) for s in S]); pc=[m([s[0][k] for s in S]) for k in keys]
gpct=round((gfm/gmax*100) if gmax else 0)
print("=== BENCH %s dur=%ds emu=%s samples=%d ==="%(LABEL,int(DUR),emu(),len(S)))
print("avg CPU%% all cores:",avgcpu,"  per-core:",["%s=%.0f"%(k,pc[i]) for i,k in enumerate(keys)])
print("CPU freq MHz mean:",[m([s[2][i] for s in S]) for i in range(len(freqs))])
print("GPU freq mean %s / max %s  (%d%% of max)"%(gfm,gmax,gpct))
print("max temp C:",mt)
print("FPS mean:",m(fps),"  Speed%% mean:",m(spd))
print("FPS source:", "/tmp/azahar_fps layer (%d samples)"%len(ffs) if ffs else ("window-title parse" if titles else "NONE (no layer file, no title FPS)"))
print("title sample:", titles[-1] if titles else "(no FPS/Speed in window title)")
cf="/storage/lowerdeck/tools/bench.csv"; os.makedirs(os.path.dirname(cf),exist_ok=True); new=not os.path.exists(cf)
import csv
with open(cf,"a",newline="") as fh:
    w=csv.writer(fh)
    if new: w.writerow(["label","emu","dur","avg_cpu"]+keys+["gpu_pct","max_temp","fps","speed_pct"])
    w.writerow([LABEL,emu(),int(DUR),avgcpu]+pc+[gpct,mt,m(fps),m(spd)])
print("CSV ->",cf)
