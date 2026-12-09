from slowapi import Limiter

from app.audit import client_ip
from app.config import settings

limiter = Limiter(key_func=client_ip, enabled=settings.rate_limit_enabled)