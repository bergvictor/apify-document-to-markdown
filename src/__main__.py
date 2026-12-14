import asyncio

# Entry point used by `python -m src` (locally and in the Docker image).
# The guard matters: extraction runs in "spawn" worker processes, which import this module again as
# `__mp_main__`; they must not start a second Actor run.
if __name__ == "__main__":
    from .main import main

    asyncio.run(main())
