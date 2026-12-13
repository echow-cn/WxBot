"""把加密的 db + wal 解密并合并成可直接查询的 sqlite 快照"""
import os, sys, struct, hashlib, hmac, shutil
try:
    from Crypto.Cipher import AES
except Exception:
    from .aes_shim import AES

PAGE_SZ=4096; SALT_SZ=16; IV_SZ=16; HMAC_SZ=64; RESERVE_SZ=80
SQLITE_HDR=b'SQLite format 3\x00'

def mac_key(enc, salt):
    return hashlib.pbkdf2_hmac("sha512", enc, bytes(b ^ 0x3a for b in salt), 2, dklen=32)

def dec_page(enc, page, pgno):
    iv=page[PAGE_SZ-RESERVE_SZ:PAGE_SZ-RESERVE_SZ+IV_SZ]
    if pgno==1:
        dec=AES.new(enc,AES.MODE_CBC,iv).decrypt(page[SALT_SZ:PAGE_SZ-RESERVE_SZ])
        return SQLITE_HDR+dec+b'\x00'*RESERVE_SZ
    dec=AES.new(enc,AES.MODE_CBC,iv).decrypt(page[:PAGE_SZ-RESERVE_SZ])
    return dec+b'\x00'*RESERVE_SZ

def parse_wal(wal_path):
    if not os.path.exists(wal_path) or os.path.getsize(wal_path)<32+24+4096:
        return []
    d=open(wal_path,'rb').read()
    magic=d[:4]
    if magic not in (b'\x37\x7f\x06\x82', b'\x37\x7f\x06\x83'):
        return []
    psz=int.from_bytes(d[8:12],'big') or 4096
    hs1=d[16:20]; hs2=d[20:24]
    fsz=24+psz
    n=(len(d)-32)//fsz
    frames=[]
    for i in range(n):
        off=32+i*fsz
        hdr=d[off:off+24]
        pgno=int.from_bytes(hdr[0:4],'big')
        commit=int.from_bytes(hdr[4:8],'big')
        if hdr[8:12]!=hs1 or hdr[12:16]!=hs2:
            break
        if pgno==0: continue
        frames.append((pgno, commit, d[off+24:off+24+psz]))
    return frames, psz

def build_snapshot(db_path, wal_path, enc, out_path):
    data=open(db_path,'rb').read()
    p1=data[:PAGE_SZ]; salt=p1[:SALT_SZ]
    mk=mac_key(enc,salt)
    h=hmac.new(mk,p1[SALT_SZ:PAGE_SZ-RESERVE_SZ+IV_SZ],hashlib.sha512); h.update(struct.pack('<I',1))
    if h.digest()!=p1[PAGE_SZ-HMAC_SZ:PAGE_SZ]:
        raise ValueError("page1 hmac fail")
    total=len(data)//PAGE_SZ
    pages={i+1: dec_page(enc, data[i*PAGE_SZ:(i+1)*PAGE_SZ], i+1) for i in range(total)}
    dbsize=total
    w=parse_wal(wal_path)
    if w:
        frames,psz=w
        last_commit=-1
        for i,(pgno,commit,raw) in enumerate(frames):
            if commit:
                last_commit=i
        if last_commit>=0:
            for pgno,commit,raw in frames[:last_commit+1]:
                pages[pgno]=dec_page(enc, raw, pgno)
            dbsize=frames[last_commit][1]
    os.makedirs(os.path.dirname(out_path),exist_ok=True)
    p1=bytearray(pages.get(1, b'\x00'*PAGE_SZ))
    if len(p1)!=PAGE_SZ: p1=bytearray(b'\x00'*PAGE_SZ)
    p1[28:32]=struct.pack('>I', dbsize)
    pages[1]=bytes(p1)
    with open(out_path,'wb') as f:
        for i in range(1,dbsize+1):
            f.write(pages.get(i, b'\x00'*PAGE_SZ))
    return dbsize

if __name__=='__main__':
    db,wal,keyhex,out=sys.argv[1],sys.argv[2],sys.argv[3],sys.argv[4]
    with open(db,'rb') as f: salt=f.read(SALT_SZ)
    enc=hashlib.pbkdf2_hmac("sha512",bytes.fromhex(keyhex),salt,256000,dklen=32)
    n=build_snapshot(db,wal,enc,out)
    import sqlite3
    c=sqlite3.connect(out)
    print("pages",n,"tables",len(c.execute("select name from sqlite_master where type='table'").fetchall()))
