import logging

from aiohttp import web

from core import config
from web.server import create_app

logger = logging.getLogger("synva")

if __name__ == "__main__":
    logger.info("%s Active on Port %s", config.BOT_NAME, config.PORT)
    web.run_app(create_app(), host="0.0.0.0", port=config.PORT)