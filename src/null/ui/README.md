# Null operator shell

Package `operator.zip` alongside `null.ui.assets` as package data. No Node runtime is needed. Instantiate `null.ui.Assets(configured_origin)` once, never from a request Host header. On GET use `assets.get(path_without_query, authenticated=valid_session)`. Send the returned headers and bytes; return 401 on PermissionError. None means continue routing to the daemon API. Only `/launch` and `/launch.js` are public.

Rebuild here with `npm ci --ignore-scripts && python assets.py`. The review controller sends the `fnull_csrf` cookie value in `X-CSRF-Token` if provisioned. The daemon must check authentication, origin and CSRF, and enforce the terminal writer lease. Keep the existing same-origin `/sessions`, `/work_orders`, `/review/queue` and `/auth` contracts. The WebSocket path is `/sessions/{id}/pty?client_id=…`.
