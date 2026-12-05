"""Copy original SAS WAVs and manifests into independent GitHub release ZIPs.
No inference, conversion, training or audio renaming. Source ZIPs accessed by
bounded HTTP Range requests; each output member is CRC-checked by zipfile.
"""
import argparse, collections, hashlib, io, json, os, pathlib, re, subprocess, urllib.request, zipfile
TAG="stakks-sas-v3-samples"
URLS={
 "drums":"https://storage.googleapis.com/docs-assets/sas-drum-pack-v3-large.zip",
 "instruments":"https://storage.googleapis.com/docs-assets/sas-instrument-pack-v3-large.zip",
}
BLOCK=16*1024*1024
TARGET=950*1024*1024
class RemoteZip(io.RawIOBase):
    def __init__(self,url,expected=None):
        self.url=url;self.pos=0;self.cache=b"";self.start=-1
        req=urllib.request.Request(url,method="HEAD",headers={"Accept-Encoding":"identity"})
        with urllib.request.urlopen(req,timeout=90) as response:
            self.size=int(response.headers["Content-Length"])
            self.etag=response.headers.get("ETag")
            self.generation=response.headers.get("x-goog-generation")
        self.identity={"bytes":self.size,"etag":self.etag,"generation":self.generation}
        if expected is not None and expected!=self.identity:raise ValueError("Source object changed")
        if not self.etag:raise ValueError("Source object lacks ETag")
    def readable(self):return True
    def seekable(self):return True
    def tell(self):return self.pos
    def seek(self,offset,whence=0):
        self.pos=offset if whence==0 else self.pos+offset if whence==1 else self.size+offset
        if self.pos<0:raise ValueError("Negative seek")
        return self.pos
    def read(self,n=-1):
        if n is None or n<0:n=self.size-self.pos
        n=max(0,min(n,self.size-self.pos));out=bytearray()
        while n:
            if not self.start<=self.pos<self.start+len(self.cache):
                self.start=self.pos//BLOCK*BLOCK
                end=min(self.size,self.start+BLOCK)-1
                req=urllib.request.Request(self.url,headers={"Range":f"bytes={self.start}-{end}","If-Match":self.etag,"Accept-Encoding":"identity"})
                for attempt in range(4):
                    try:
                        with urllib.request.urlopen(req,timeout=180) as response:
                            if response.status!=206 or response.headers.get("Content-Range")!=f"bytes {self.start}-{end}/{self.size}":raise ValueError("Range response invalid")
                            self.cache=response.read()
                            if len(self.cache)!=end-self.start+1:raise ValueError("Short range")
                        break
                    except Exception:
                        self.cache=b""
                        if attempt==3:raise
                if not self.cache:raise ValueError("Empty range")
            local=self.pos-self.start
            take=min(n,len(self.cache)-local)
            out.extend(self.cache[local:local+take]);self.pos+=take;n-=take
        return bytes(out)
def safe_member(i):
    p=pathlib.PurePosixPath(i.filename)
    if p.is_absolute() or ".." in p.parts or "\\" in i.filename or (i.external_attr>>16)&0o170000==0o120000:raise ValueError("Unsafe archive member "+i.filename)
    return not i.is_dir()
def layout(z):
    members=sorted((i for i in z.infolist() if safe_member(i)),key=lambda x:x.header_offset)
    if len({i.filename for i in members})!=len(members):raise ValueError("Duplicate paths")
    groups=[];group=[];size=0
    for i in members:
        if i.file_size>TARGET:raise ValueError("Individual member exceeds shard target")
        if group and size+i.file_size>TARGET:
            groups.append(group);group=[];size=0
        group.append(i);size+=i.file_size
    if group:groups.append(group)
    return groups
def summary(group):
    return {"members":len(group),"wav":sum(i.filename.lower().endswith(".wav") for i in group),"manifests":sum(pathlib.PurePosixPath(i.filename).name=="manifest.json" for i in group),"uncompressed_bytes":sum(i.file_size for i in group)}
def dump(path,data):
    pathlib.Path(path).write_text(json.dumps(data,ensure_ascii=False,separators=(",",":"))+"\n",encoding="utf-8")
def gh(*args):
    subprocess.run(["gh",*args],check=True)
def plan():
    p={"tag":TAG,"source":"Signals & Sorcery pre-built v3 samples","license_claim":"CC0 as confirmed by STAKKS owner; audio-pack-specific declaration not independently verified","sources":{},"shards":[]}
    for kind,url in URLS.items():
        raw=RemoteZip(url)
        with zipfile.ZipFile(raw) as z:
            groups=layout(z)
            total=summary([i for group in groups for i in group])
            if total["wav"]<=0:raise ValueError("No audio in "+kind)
            if kind=="drums" and total["wav"]!=10359:raise ValueError("Unexpected drum count")
            if kind=="instruments" and total["manifests"]!=5475:raise ValueError("Unexpected instrument count")
            p["sources"][kind]={"url":url,"identity":raw.identity,**total}
            for n,group in enumerate(groups):
                p["shards"].append({"kind":kind,"number":n,"asset":f"sas-{kind}-v3-{n+1:03d}.zip",**summary(group)})
    dump("sas-pack-plan.json",p)
    print(json.dumps(p["sources"],indent=2))
    print("ZIP shards:",len(p["shards"]))
    with open(os.environ["GITHUB_OUTPUT"],"a") as f:
        f.write("matrix="+json.dumps({"include":[{"kind":s["kind"],"number":s["number"]} for s in p["shards"]]},separators=(",",":"))+"\n")
def shard(kind,number):
    p=json.loads(pathlib.Path("sas-pack-plan.json").read_text())
    source=p["sources"][kind];spec=next(s for s in p["shards"] if s["kind"]==kind and s["number"]==number)
    raw=RemoteZip(source["url"],source["identity"])
    asset=spec["asset"];index=[]
    with zipfile.ZipFile(raw) as src,zipfile.ZipFile(asset,"w",compression=zipfile.ZIP_STORED,allowZip64=True) as out:
        group=layout(src)[number]
        if summary(group)!={k:spec[k] for k in summary(group)}:raise ValueError("Shard layout changed")
        for i in group:
            data=src.read(i)
            if i.filename.lower().endswith(".wav") and (len(data)<44 or data[:4] not in (b"RIFF",b"RF64") or data[8:12]!=b"WAVE"):
                raise ValueError("Invalid WAV header "+i.filename)
            out.writestr(i.filename,data)
            index.append({"path":i.filename,"bytes":i.file_size,"crc32":f"{i.CRC:08x}","sha256":hashlib.sha256(data).hexdigest(),"asset":asset})
    # Each member can be recovered independently; exact PCM and JSON bytes retained.
    with zipfile.ZipFile(asset) as z:
        if z.testzip() is not None:raise ValueError("Output ZIP CRC failure")
        for i,row in zip(z.infolist(),index):
            row["header_offset"]=i.header_offset
            row["compressed_bytes"]=i.compress_size
            row["compression"]=i.compress_type
    with open(asset,"rb") as f:digest=hashlib.file_digest(f,"sha256").hexdigest()
    if os.path.getsize(asset)>=2_000_000_000:raise ValueError("GitHub asset too large")
    dump(asset+".index.json",{"asset":asset,"sha256":digest,"bytes":os.path.getsize(asset),"source":kind,"members":index})
    gh("release","upload",TAG,asset,asset+".index.json","--repo",os.environ["GITHUB_REPOSITORY"],"--clobber")
    print("Uploaded",asset,len(index),"members",digest)
def validate():
    p=json.loads(pathlib.Path("sas-pack-plan.json").read_text())
    repo=os.environ["GITHUB_REPOSITORY"]
    releases=json.loads(subprocess.check_output(["gh","api","--paginate","--slurp",f"repos/{repo}/releases?per_page=100"],text=True))
    release=next((r for page in releases for r in page if r["tag_name"]==TAG),None)
    if release is None:raise ValueError("Existing SAS draft release not found")
    pages=json.loads(subprocess.check_output(["gh","api","--paginate","--slurp",f"repos/{repo}/releases/{release['id']}/assets?per_page=100"],text=True))
    assets={a["name"]:a for page in pages for a in page}
    complete=[];totals=collections.Counter()
    for s in p["shards"]:
        asset=s["asset"];meta=asset+".index.json"
        if asset not in assets or meta not in assets:raise ValueError("Missing assets "+asset)
        gh("release","download",TAG,"--repo",repo,"--pattern",meta,"--clobber")
        m=json.loads(pathlib.Path(meta).read_text())
        a=assets[asset]
        if a["state"]!="uploaded" or a["size"]!=m["bytes"] or len(m["members"])!=s["members"]:raise ValueError("Incomplete shard "+asset)
        if a.get("digest") and a["digest"]!="sha256:"+m["sha256"]:raise ValueError("Asset digest mismatch "+asset)
        wav=sum(x["path"].lower().endswith(".wav") for x in m["members"])
        manifests=sum(pathlib.PurePosixPath(x["path"]).name=="manifest.json" for x in m["members"])
        if wav!=s["wav"] or manifests!=s["manifests"]:raise ValueError("Member counts mismatch")
        totals["wav"]+=wav;totals["manifests"]+=manifests
        complete.append({**s,"sha256":m["sha256"],"bytes":m["bytes"],"index":meta,"url":a["browser_download_url"]})
    dump("sas-library-index.json",{"complete":True,"sources":p["sources"],"shards":complete,"totals":dict(totals),"license_claim":p["license_claim"]})
    gh("release","upload",TAG,"sas-library-index.json","--repo",repo,"--clobber")
    gh("release","edit",TAG,"--repo",repo,"--draft=false")
    print("Published verified SAS library:",dict(totals),len(complete),"ZIPs")
if __name__=="__main__":
    ap=argparse.ArgumentParser();ap.add_argument("command",choices=["plan","shard","validate"]);ap.add_argument("--kind",choices=URLS);ap.add_argument("--number",type=int);a=ap.parse_args()
    if a.command=="plan":plan()
    elif a.command=="shard":shard(a.kind,a.number)
    else:validate()
