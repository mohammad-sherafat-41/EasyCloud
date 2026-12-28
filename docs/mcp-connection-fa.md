# اتصال MCP به EasyCloud — وضعیت 2026-12-27

## مشخصات اتصال
- MCP Endpoint: `https://cloud.example.com/mcp`
- OAuth Authorization: `https://cloud.example.com/oauth/authorize`
- OAuth Token: `https://cloud.example.com/oauth/token`
- Dynamic Client Registration: `https://cloud.example.com/oauth/register`
- Redirect URI (Muse): `https://agent.meta.ai/api/hatch/oauth/callback`
- Grant: Authorization Code + PKCE
- Scopes: `mcp:tools`، `mcp:read`، `mcp:write`
- نام کلاینت پیشنهادی: `MUSE Agent`

## وضعیت تأییدشده
- ثبت کلاینت از مسیر DCR (`/oauth/register`) کار می‌کند.
- با وجود DCR، کارت اتصال Muse هنوز Client ID و Client Secret خواست؛ اتصال MCP به Muse هنوز کامل نشده است و نباید «متصل» گزارش شود.
- هیچ Client Secret یا توکنی در این سند یا در Git ثبت نمی‌شود.

## صفحه تنظیمات MCP در داشبورد
- ورود به داشبورد infra-dash کار می‌کند.
- صفحه «تنظیمات و کلید MCP» روی `...` گیر می‌کرد؛ علت: `loadAiSettings()` فقط از داخل `refreshAll()` صدا زده می‌شد و خطا/تایم‌اوت مدیریت نمی‌شد.
- اصلاح در commit `0cba4b1` ثبت شد، اما هنوز روی سرور زنده نیست (به سند استقرار مراجعه شود).
