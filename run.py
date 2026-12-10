from app.main import create_app
from app.config import settings

if __name__=='__main__':
    cfg=settings()
    create_app(cfg).run(host=cfg.host,port=cfg.port,debug=False,use_reloader=False)
