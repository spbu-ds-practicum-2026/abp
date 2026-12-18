import os

import uvicorn

if __name__ == "__main__":
    uvicorn.run(
        "services.demonstration.app:app",
        host=os.getenv("DEMO_HOST", "127.0.0.1"),
        port=int(os.getenv("DEMO_PORT", "8787")),
        loop="asyncio",
        timeout_graceful_shutdown=2,
    )
