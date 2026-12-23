import ok
from src.config import config

if __name__ == '__main__':
    config = config
    config['debug'] = True
    ok = ok.OK(config)
    from src.kibo import kicked, mirror
    kicked.remember()                   # 见 main.py
    mirror.arm()
    ok.start()
