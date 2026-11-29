#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/../../.."
unset GMG_BLOB_ACCOUNT_URL
if [[ ${NIGHTSHIFT_AZURITE_CONNECTION_STRING+x} ]]; then
  python3 - <<'PYTHON'
import os
from urllib.parse import urlsplit

settings = [
    (key.upper(), value) for field in os.environ["NIGHTSHIFT_AZURITE_CONNECTION_STRING"].split(";")
    for key, separator, value in [field.partition("=")]
    if separator
]
try:
    [endpoint] = [value for key, value in settings if key == "BLOBENDPOINT"]
    if any(key in {"USEDEVELOPMENTSTORAGE", "BLOBSECONDARYENDPOINT"} for key, _ in settings):
        raise ValueError
    url = urlsplit(endpoint)
    if (url.scheme != "http" or url.netloc != f"127.0.0.1:{url.port}"
            or not url.port or url.query or url.fragment):
        raise ValueError
except ValueError:
    raise SystemExit("Azurite Blob endpoint must use HTTP on 127.0.0.1 with an explicit port.")
PYTHON
  export GMG_BLOB_CONNECTION_STRING="$NIGHTSHIFT_AZURITE_CONNECTION_STRING"
  PYTHONPATH=. exec python3 tests/test_almashines_sync.py --azurite
fi

image=mcr.microsoft.com/azure-storage/azurite:3.35.0
key="$(python3 -c 'import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())')"
account=gmgsyncfixture
container="$(docker run --pull=never --rm -d -p 127.0.0.1::10000 \
  -e "AZURITE_ACCOUNTS=$account:$key" "$image" \
  azurite-blob --blobHost 0.0.0.0 --disableProductStyleUrl --silent --location /data)"
trap 'docker stop "$container" >/dev/null' EXIT
address="$(docker port "$container" 10000/tcp)"
port="${address##*:}"
python3 - "$port" <<'PY'
import socket
import sys
import time

for attempt in range(50):
    try:
        with socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=1):
            break
    except OSError:
        time.sleep(0.2)
else:
    raise SystemExit("Local Azurite did not start")
PY
export GMG_BLOB_CONNECTION_STRING="DefaultEndpointsProtocol=http;AccountName=$account;AccountKey=$key;BlobEndpoint=http://127.0.0.1:$port/$account"
PYTHONPATH=. python3 tests/test_almashines_sync.py --azurite
