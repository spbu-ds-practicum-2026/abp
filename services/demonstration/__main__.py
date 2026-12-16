import uvicorn

if __name__ == "__main__":
    uvicorn.run(
        "services.demonstration.app:app",
        host="127.0.0.1",
        port=8787,
        loop="asyncio",
        timeout_graceful_shutdown=2,
    )
