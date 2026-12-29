"""Explicit independent Linux worker executable, not registered or deployed.

stdin: one short-lived signed private grant. An inherited private result FD 3
carries bounded signed output or fixed unavailable. Raw content never goes to
stdout/stderr. A trusted private supervisor must enforce caller authentication,
wall-clock timeout and no public route.
"""
import os
import re
import resource
import sys

# Apply limits before loading Arrow, crypto, or SDK modules.
resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024**2, 16 * 1024**2))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

from contextlib import contextmanager
from pathlib import Path
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from private_historical_raw_protocol import MAX_TOKEN, UNAVAILABLE, PrivateGrantVerifier, parse, require
from private_historical_raw_worker import FileGrantCatalog, PrivateRawWorker, write_private_result
from historical_archive_service import Storage, S3ExactVersionReader


def read_file(path, limit):
    require(isinstance(path,str) and 0<len(path)<=4096)
    with Path(path).open('rb') as f:
        data=f.read(limit+1)
    require(0<len(data)<=limit)
    return data


def ecs_fetch_factory(storage):
    @contextmanager
    def factory(deadline):
        # No environment credentials, web identity, profile, endpoint override,
        # proxy or EC2 fallback; only the dedicated isolated ECS task role.
        permitted={"AWS_REGION","AWS_DEFAULT_REGION","AWS_EC2_METADATA_DISABLED","AWS_CONFIG_FILE",
                   "AWS_SHARED_CREDENTIALS_FILE","AWS_CONTAINER_CREDENTIALS_RELATIVE_URI"}
        require(not (set(k for k in os.environ if k.startswith('AWS_'))-permitted)
                and os.environ.get('AWS_EC2_METADATA_DISABLED')=='true'
                and os.environ.get('AWS_CONFIG_FILE')=='/dev/null'
                and os.environ.get('AWS_SHARED_CREDENTIALS_FILE')=='/dev/null'
                and os.environ.get('HOME')=='/nonexistent'
                and re.fullmatch(r'/v2/credentials/[A-Za-z0-9_-]{1,128}', os.environ.get('AWS_CONTAINER_CREDENTIALS_RELATIVE_URI','')))
        import boto3
        from botocore.config import Config
        session=boto3.Session(region_name=storage.region)
        creds=session.get_credentials()
        require(creds is not None and creds.method=='container-role')
        config=Config(connect_timeout=2,read_timeout=2,retries={'total_max_attempts':1},max_pool_connections=1,
                      proxies={},ignore_configured_endpoint_urls=True)
        client=session.client('s3',region_name=storage.region,config=config)
        try:
            yield S3ExactVersionReader(client,storage,deadline=deadline).fetch
        finally:
            client.close()
    return factory


def main():
    try:
        # One protected, server-owned launch config; no paths in the grant.
        require(len(sys.argv)==2 and os.getuid()!=0 and os.environ.get("PRIVATE_RAW_RESULT_FD")=="3")
        config=parse(read_file(sys.argv[1],64*1024),64*1024)
        require(isinstance(config,dict) and set(config)=={'catalog_file','issuer','issuer_public_key_file','response_private_key_file','storage'}
                and isinstance(config['storage'],dict) and set(config['storage'])=={'bucket','owner','region'})
        key=load_pem_private_key(read_file(config['response_private_key_file'],32*1024),password=None)
        require(isinstance(key,Ed25519PrivateKey))
        verifier=PrivateGrantVerifier(issuer=config['issuer'],public_key=read_file(config['issuer_public_key_file'],32*1024))
        catalog=FileGrantCatalog(config['catalog_file'])
        storage=Storage(**config['storage'])
        raw=sys.stdin.buffer.read(MAX_TOKEN+1);require(0<len(raw)<=MAX_TOKEN)
        token=raw.decode('ascii')
        worker=PrivateRawWorker(verifier=verifier,lookup_plan=catalog.lookup,fetch_factory=ecs_fetch_factory(storage),response_key=key)
        write_private_result(3,worker.handle(token))
        return 0
    except BaseException:
        try: write_private_result(3,UNAVAILABLE)
        except BaseException: pass
        return 1

if __name__=='__main__':raise SystemExit(main())
