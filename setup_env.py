"""Create a private .env with freshly generated keys; never overwrite an existing file."""
from pathlib import Path
import secrets

root=Path(__file__).resolve().parent
path=root/'.env'
if path.exists():
    print('.env already exists; it was not modified.')
else:
    text=(root/'.env.example').read_text(encoding='utf-8')
    for key in ('API_ADMIN_KEY','API_READ_KEY'):
        text=text.replace(f'{key}=\n',f'{key}={secrets.token_urlsafe(48)}\n')
    with path.open('x',encoding='utf-8') as f:
        f.write(text)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    print('Created .env with new API keys. Edit DB_HOST, DB_NAME, DB_USER and DB_PASSWORD before init.')
