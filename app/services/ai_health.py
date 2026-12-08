"""Cached, read-only reachability checks; never invoke paid model inference."""
import asyncio
import json
from time import monotonic

import httpx


def model_output_limit(body, model):
    try:
        catalog = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(catalog, dict) or not isinstance(catalog.get('data'), list):
        return None
    for entry in catalog['data']:
        if isinstance(entry, dict) and entry.get('id') == model:
            provider = entry.get('top_provider')
            for limit in ((provider or {}).get('max_completion_tokens') if isinstance(provider, dict) else None,
                          entry.get('max_completion_tokens'), entry.get('max_output_tokens')):
                if type(limit) is int and limit > 0:
                    return limit
    return None


class ApiHealth:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.signature = None
        self.checked = 0
        self.result = None

    async def check(self, settings, transport=None):
        if not settings.api_url or not settings.model:
            return {'configured':False,'available':False,'message':'Skonfiguruj adres API i model w Ustawieniach AI'}
        key = settings.api_key.get_secret_value() if settings.api_key else ''
        signature = (settings.api_url, settings.model, key)
        async with self.lock:
            if self.signature == signature and self.result is not None and monotonic()-self.checked < 30:
                return self.result
            base = settings.api_url.removesuffix('/chat/completions')
            headers = {'Authorization':f'Bearer {key}'} if key else {}
            try:
                async with httpx.AsyncClient(timeout=3, trust_env=False, follow_redirects=False, transport=transport) as client:
                    async with asyncio.timeout(4):
                        async with client.stream('GET', base+'/models', headers=headers) as response:
                            status = response.status_code
                            limit = None
                            if status == 200:
                                body = bytearray()
                                async for chunk in response.aiter_bytes():
                                    if len(body) + len(chunk) > 4 * 1024 * 1024:
                                        break
                                    body.extend(chunk)
                                else:
                                    limit = model_output_limit(body, settings.model)
                        if status in {404,405,501}:
                            async with client.stream('HEAD', base+'/chat/completions', headers=headers) as response:
                                status = response.status_code
                                available = 200 <= status < 300 or status == 405
                        else:
                            available = 200 <= status < 300
                message = ('Serwer API odpowiada. Test połączenia sprawdza konkretny model i żądanie.' if available
                           else 'API odrzuciło uwierzytelnienie' if status in {401,403}
                           else f'API odpowiada HTTP {status}; sprawdź konfigurację')
                result = {'configured':True,'available':available,'message':message}
                if limit:
                    result['max_output_tokens'] = limit
            except (httpx.HTTPError, TimeoutError):
                result = {'configured':True,'available':False,'message':'Brak odpowiedzi API; sprawdź adres i sieć'}
            self.signature,self.checked,self.result = signature,monotonic(),result
            return result
