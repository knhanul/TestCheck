"""Create private Docker Compose settings once, before first launch."""
from pathlib import Path
from secrets import token_urlsafe
import os
from base64 import urlsafe_b64encode
file=Path(__file__).with_name('.env')
with open(os.open(file,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'w') as out:
    out.write('CHECK_PASSWORD='+token_urlsafe(24)+'\nSTOCKAPP_SECRETS_KEY='+urlsafe_b64encode(os.urandom(32)).decode()+'\n')
print('Created .env. Username: admin. Use CHECK_PASSWORD in .env to sign in.')
