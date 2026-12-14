import uvicorn

from . import config

if __name__ == "__main__":
    print(f"NIFTY Terminal on http://{config.HOST}:{config.PORT}  (data={config.DATA_PROVIDER}, broker={config.BROKER})")
    uvicorn.run("backend.main:app", host=config.HOST, port=config.PORT, log_level="info")
