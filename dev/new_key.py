"""Crea una clave para un servicio: python dev/new_key.py billing"""

import hashlib
import secrets
import sys

key = secrets.token_urlsafe(32)
print(f"Clave para {sys.argv[1]} (no se guarda en ningún lado): {key}")
print(f'Para API_KEYS: "{sys.argv[1]}": "{hashlib.sha256(key.encode()).hexdigest()}"')
