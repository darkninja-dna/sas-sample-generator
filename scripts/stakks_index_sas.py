"""Index every published SAS v3 WAV against its real audio, never generate audio.
Store full inventory separately from eligible sparse FFT templates. All 94
immutable audio archives are retained; pitched metadata is checked against
publisher manifests at merge. No arbitrary source/category quotas.
"""
import argparse, collections, gzip, hashlib, io, json, math, os, pathlib, re, struct, subprocess, zipfile
import numpy as np
import requests
import soundfile as sf
from scipy.signal import correlate, resample_poly
ROOT="https://github.com/darkninja-dna/sas-sample-generator/releases/download/stakks-sas-v3-samples/"
TAG="stakks-sas-v3-samples"
RATE=16000
HITS={"kick","snare-standard","snare-rim","clap","hat-closed","hat-open","cymbal-ride","cymbal-crash","cymbal-splash","tamborine","tambourine","shaker","tom-hi","tom-mid","tom-low","foley-perc"}
def hash_file(path):
    with open(path,"rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()
def gh(*args):
    subprocess.run(["gh",*args,"--repo",os.environ["GITHUB_REPOSITORY"]],check=True)
def save(path,obj):
    pathlib.Path(path).write_bytes(gzip.compress(json.dumps(obj,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode(),compresslevel=6,mtime=0))
def read(path):
    return json.loads(pathlib.Path(path).read_text())
def read_gz(path):
    return json.loads(gzip.decompress(pathlib.Path(path).read_bytes()))
def rms80(pcm):
    if not len(pcm):return np.zeros(0)
    return np.sqrt(np.mean(np.pad(pcm,(0,(-len(pcm))%80)).reshape(-1,80)**2,axis=1))
def attack(pcm):
    env=rms80(pcm[:RATE*2])
    if not len(env) or env.max()<1e-5:return None
    return max(0,(int(np.flatnonzero(env>=max(1e-5,env.max()*.025))[0])-1)*80)
def feature(pcm,start,n):
    p=np.zeros(n,dtype=np.float64)
    q=pcm[start:start+n];p[:len(q)]=q
    full=np.abs(np.fft.rfft(p*np.hanning(n)))[:n//2]*np.minimum(2,.75+np.sqrt(np.arange(n//2)/128))/n
    bins=np.argsort(-full[1:],kind="stable")[:160]+1
    v=full[bins];length=np.linalg.norm(v)
    if length<1e-5:return None
    return {"bins":bins.tolist(),"values":np.round(v/length,5).tolist()}
def pitch_at(pcm,start):
    x=pcm[start:start+4800].astype(np.float64)
    if len(x)<1200 or np.std(x)<1e-5:return None
    x-=x.mean()
    lagmax=min(1000,len(x)//3)
    width=len(x)-lagmax
    # YIN normalized difference at a fixed overlap width, calculated with FFT.
    a=x[:width];c=correlate(x,a,mode="valid",method="fft")[:lagmax+1]
    e=np.concatenate(([0.],np.cumsum(x*x)))
    d=np.maximum(0,e[width]+e[np.arange(lagmax+1)+width]-e[np.arange(lagmax+1)]-2*c)
    cm=np.ones(len(d));den=np.cumsum(d[1:])
    cm[1:]=np.divide(d[1:]*np.arange(1,len(d)),den,out=np.ones(len(d)-1),where=den>1e-12)
    minima=np.flatnonzero((cm[1:-1]<=cm[:-2])&(cm[1:-1]<cm[2:])&(cm[1:-1]<.22))+1
    minima=minima[minima>=3]
    if not len(minima):return None
    k=int(minima[0]);a,b,c=cm[k-1:k+2]
    off=.5*(a-c)/(a-2*b+c) if abs(a-2*b+c)>1e-10 else 0.
    midi=69+12*math.log2(RATE/(k+float(np.clip(off,-.5,.5)))/440)
    if not 0<=midi<=127 or abs(midi-round(midi))>.40:return None
    return (int(round(midi)),float(b))
def measure(pcm,at):
    found=[p for s in (.04,.20,.45,.75) if (p:=pitch_at(pcm,at+int(s*RATE))) is not None]
    if not found:return None
    counts=collections.Counter(p[0] for p in found)
    note,n=counts.most_common(1)[0]
    # One exceptionally periodic short note may be valid. Repeated windows
    # must agree; no automatic octave relabel of an instrument zone.
    if n>=2 and n>len(found)/2:return note
    if len(found)==1 and found[0][1]<.07:return note
    return None
def describe(path,kind):
    p=pathlib.PurePosixPath(path)
    if kind=="instruments":
        if p.parent.name!="zones" or not re.fullmatch(r"\d{3}\.wav",p.name,re.I):
            raise ValueError("Unexpected instrument WAV path "+path)
        return p.parent.parent.parent.name,p.parent.parent.as_posix(),int(p.stem)
    return p.parent.name,p.parent.as_posix(),None
def classify(raw,kind,category,expected):
    try:
        # Only the beginning is needed for these same onset / steady-state
        # templates. Original complete sample is still verified and playable.
        with sf.SoundFile(io.BytesIO(raw)) as f:
            sr=f.samplerate;channels=f.channels;duration=len(f)/sr
            if not 8000<=sr<=192000 or not 1<=channels<=8 or not .02<=duration<=60:
                return None,[],"unsupported duration or format"
            pcm=f.read(min(len(f),sr*2),dtype="float32",always_2d=True).mean(axis=1,dtype=np.float32)
        g=math.gcd(sr,RATE);pcm=resample_poly(pcm,RATE//g,sr//g).astype(np.float32) if sr!=RATE else pcm
        at=attack(pcm)
        if at is None:return None,[],"silent recording"
        midi=None
        if kind=="instruments" or category in {"808","808-bass"}:
            measured=measure(pcm,at)
            if measured is None:return expected,[],"pitch not independently confirmed"
            if expected is not None and measured!=expected:return expected,[],"pitch disagrees with publisher zone"
            midi=measured
        elif category not in HITS:
            return None,[],"FX / non-percussion; retained, not automatic note substitution"
        p=pcm[at:]
        features=[feature(p,0,1024)] if midi is None else [feature(p,0,4096),feature(p,min(int(.18*RATE),max(0,len(p)-4096)),4096)]
        features=[x for x in features if x is not None]
        return midi,features,"" if features else "no stable spectral template"
    except (RuntimeError,ValueError,OverflowError) as e:return expected,[],"decode or analysis failed: "+str(e)[:120]
def fetch_range(asset,offset,n,digest):
    with requests.get(ROOT+asset,headers={"Range":f"bytes={offset}-{offset+n-1}","Accept-Encoding":"identity"},stream=True,timeout=(30,120)) as response:
        if response.status_code!=206:raise ValueError("GitHub asset does not support bounded audio retrieval: "+str(response.status_code))
        if not response.headers.get("Content-Range","").startswith(f"bytes {offset}-{offset+n-1}/"):raise ValueError("Bad Content-Range")
        raw=response.raw.read(n+1)
        if len(raw)!=n or hashlib.sha256(raw).hexdigest()!=digest:raise ValueError("GitHub range WAV checksum mismatch")
def scan(asset):
    index=read("sas-library-index.json")
    spec=next(s for s in index["shards"] if s["asset"]==asset)
    meta_name=spec["index"]
    gh("release","download",TAG,"--pattern",asset,"--clobber")
    gh("release","download",TAG,"--pattern",meta_name,"--clobber")
    metadata=read(meta_name)
    if hash_file(asset)!=spec["sha256"] or pathlib.Path(asset).stat().st_size!=spec["bytes"]:
        raise ValueError("Original uploaded audio archive checksum mismatch")
    known={r["path"]:r for r in metadata["members"]}
    rows=[];features=[];manifests=[]
    with zipfile.ZipFile(asset) as z,open(asset,"rb") as file:
        for i in z.infolist():
            original=known[i.filename]
            if i.file_size!=original["bytes"] or i.header_offset!=original["header_offset"] or i.compress_type!=0:
                raise ValueError("Unexpected source byte offset")
            if not (i.filename.lower().endswith(".wav") or pathlib.PurePosixPath(i.filename).name=="manifest.json"):continue
            raw=z.read(i)
            digest=hashlib.sha256(raw).hexdigest()
            if digest!=original["sha256"]:raise ValueError("Original source member hash mismatch")
            if pathlib.PurePosixPath(i.filename).name=="manifest.json":
                m=json.loads(raw)
                parent=pathlib.PurePosixPath(i.filename).parent
                zones=[]
                for item in m["zones"]:
                    p=pathlib.PurePosixPath(item["sample"])
                    if p.is_absolute() or ".." in p.parts:raise ValueError("Unsafe publisher zone")
                    zones.append({"path":(parent/p).as_posix(),"midi":item["root_midi"]})
                manifests.append({"group":parent.as_posix(),"category":m["category_id"],"id":m["instrument_id"],"prompt":str(m.get("prompt","")),"zones":zones})
                continue
            file.seek(i.header_offset);head=file.read(30)
            if head[:4]!=b"PK\x03\x04":raise ValueError("Invalid ZIP local header")
            filename_len,extra_len=struct.unpack_from("<HH",head,26)
            offset=i.header_offset+30+filename_len+extra_len
            category,group,expected=describe(i.filename,spec["kind"])
            if expected is not None and not 0<=expected<=127:raise ValueError("Invalid zone MIDI")
            midi,templates,reason=classify(raw,spec["kind"],category,expected)
            sample_id="ai-sas:"+hashlib.sha256((spec["kind"]+"/"+i.filename).encode()).hexdigest()
            row={"id":sample_id,"path":i.filename,"asset":asset,"offset":offset,"bytes":i.file_size,"sha256":digest,"category":category,"group":group,"midi":midi,"publisherMidi":expected,"eligible":bool(templates),"reason":reason}
            rows.append(row)
            if templates:features.append({"id":sample_id,"midi":midi,"features":templates})
    if len(rows)!=spec["wav"] or len(manifests)!=spec["manifests"]:raise ValueError("Shard missing samples/manifests")
    if rows:
        first=next((r for r in rows if r["eligible"]),rows[0])
        fetch_range(asset,first["offset"],first["bytes"],first["sha256"])
    prefix=asset.removesuffix(".zip")
    cat=prefix+".catalog.bin";fft=prefix+".features.bin"
    save(cat,{"rows":rows,"manifests":manifests})
    save(fft,features)
    gh("release","upload",TAG,cat,fft,"--clobber")
    print(asset,"WAVs",len(rows),"eligible",len(features),"manifests",len(manifests),"withheld",dict(collections.Counter(r["reason"] for r in rows if not r["eligible"])),flush=True)
def finalize():
    index=read("sas-library-index.json")
    release_pages=json.loads(subprocess.check_output(["gh","api","--paginate","--slurp",f"repos/{os.environ['GITHUB_REPOSITORY']}/releases?per_page=100"],text=True))
    release=next(r for page in release_pages for r in page if r["tag_name"]==TAG)
    asset_pages=json.loads(subprocess.check_output(["gh","api","--paginate","--slurp",f"repos/{os.environ['GITHUB_REPOSITORY']}/releases/{release['id']}/assets?per_page=100"],text=True))
    assets={a["name"]:a for page in asset_pages for a in page}
    # Download metadata and feature indexes only, never repeat WAV transfer.
    gh("release","download",TAG,"--pattern","*.catalog.bin","--pattern","*.features.bin","--clobber")
    rows=[];manifests=[];shards=[];unique=set()
    for s in index["shards"]:
        prefix=s["asset"].removesuffix(".zip")
        cat=prefix+".catalog.bin";fft=prefix+".features.bin"
        data=read_gz(cat);feature_rows=read_gz(fft);r=data["rows"]
        if len(r)!=s["wav"] or len(data["manifests"])!=s["manifests"]:raise ValueError("Incomplete SAS index shard")
        if len({x["id"] for x in r})!=len(r) or unique.intersection(x["id"] for x in r):raise ValueError("Duplicate sample identity")
        unique.update(x["id"] for x in r)
        expected={x["id"]:x["midi"] for x in r if x["eligible"]}
        if len(feature_rows)!=len(expected) or {x["id"]:x["midi"] for x in feature_rows}!=expected:raise ValueError("Template inventory mismatch")
        for name in (cat,fft):
            a=assets[name]
            if a["state"]!="uploaded" or a["size"]!=pathlib.Path(name).stat().st_size or a.get("digest")!="sha256:"+hash_file(name):raise ValueError("Published feature asset hash mismatch")
        rows.extend(r);manifests.extend(data["manifests"])
        shards.append({"file":fft,"sha256":hash_file(fft),"bytes":pathlib.Path(fft).stat().st_size,"asset":s["asset"],"wav":len(r),"eligible":len(feature_rows),"archiveBytes":s["bytes"],"archiveSha256":s["sha256"]})
    if len(rows)!=78183 or len(manifests)!=5475 or len(shards)!=94:raise ValueError("Full SAS inventory incomplete")
    zones={};groups={}
    for m in manifests:
        if m["group"] in groups:raise ValueError("Duplicate publisher instrument")
        groups[m["group"]]=m
        for z in m["zones"]:
            if z["path"] in zones:raise ValueError("Duplicate publisher zone")
            zones[z["path"]]=(m["group"],z["midi"])
    instruments=[r for r in rows if r["publisherMidi"] is not None]
    if len(instruments)!=67824 or len(zones)!=len(instruments):raise ValueError("Manifest zone count mismatch")
    for r in instruments:
        if zones.get(r["path"])!=(r["group"],r["publisherMidi"]):raise ValueError("WAV does not match published zone: "+r["path"])
        m=groups[r["group"]]
        if m["category"]!=r["category"]:raise ValueError("Publisher category mismatch")
    for r in rows:
        m=groups.get(r["group"])
        # Preserve publisher identity, not a claim that a synthetic prompt
        # has been independently recognized as the named acoustic instrument.
        r["instrument"]=("AI / synthetic · SAS "+r["category"]+" · "+m["id"]) if m else "AI / synthetic · SAS "+r["category"]
    # Preserve exact source identity and all unavailable/FX entries, even
    # though only independently usable templates enter automatic matching.
    save("sas-catalog.bin",rows)
    counts=collections.Counter(r["category"] for r in rows)
    eligible=sum(r["eligible"] for r in rows)
    manifest={"schema":1,"state":"complete","source":"Signals & Sorcery SAS v3","sourceTag":TAG,"wav":len(rows),"instruments":len(manifests),"drums":10359,"pitchedZones":67824,"eligible":eligible,"withheld":len(rows)-eligible,"categories":dict(counts),"withheldReasons":dict(collections.Counter(r["reason"] for r in rows if not r["eligible"])),"catalog":{"file":"sas-catalog.bin","bytes":pathlib.Path("sas-catalog.bin").stat().st_size,"sha256":hash_file("sas-catalog.bin")},"shards":shards}
    if not eligible or sum(s["eligible"] for s in shards)!=eligible:raise ValueError("No complete eligible SAS index")
    pathlib.Path("sas-index-manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
    gh("release","upload",TAG,"sas-catalog.bin","sas-index-manifest.json","--clobber")
    print("SAS INDEX COMPLETE",json.dumps({k:v for k,v in manifest.items() if k not in {"shards","categories"}}),flush=True)
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("action",choices=["plan","scan","finalize"]);p.add_argument("--asset");a=p.parse_args()
    if a.action=="plan":
        c=read("sas-library-index.json")
        assert c["complete"] and c["totals"]=={"wav":78183,"manifests":5475} and len(c["shards"])==94
        with open(os.environ["GITHUB_OUTPUT"],"a") as f:f.write("matrix="+json.dumps({"include":[{"asset":s["asset"]} for s in c["shards"]]},separators=(",",":"))+"\n")
    elif a.action=="scan":scan(a.asset)
    else:finalize()
