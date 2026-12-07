# autoclip-fork-sync (Cloudflare Worker)

Hourly (at :17 UTC) checks whether `zhouxiaoka/autoclip:main` has commits not
yet in `Aayush-Loha-ni/autoclip:youtube-graft-main`. If yes, starts the fork's
"Fork Upstream Sync" workflow via `workflow_dispatch`. That workflow merges,
gates on the ancestor check, and only builds/releases on a real merge.

## One-time setup (user steps)

1. **GitHub fine-grained PAT** (only you can create this):
   GitHub → Settings → Developer settings → Fine-grained tokens →
   - Resource owner: `Aayush-Loha-ni`, Repository access: only `autoclip`
   - Permissions → Actions: **Read and write** (nothing else)
   - Expiration: e.g. 90 days (renew before it lapses!)
2. **Cloudflare login**: `npx wrangler login` (browser approval).
   No Cloudflare account? Sign up free at cloudflare.com first.
3. **Store the PAT as a Worker secret** (paste at the prompt, never in chat/code):
   `npx wrangler secret put GH_DISPATCH_PAT`
4. **Deploy**: `npx wrangler deploy`

## Test manually

- `npx wrangler tail` then wait for :17, or temporary local run:
  `npx wrangler dev` doesn't fire cron; use dashboard → Worker → Triggers →
  "Invoke" is not available — instead temporarily dispatch from GitHub UI to
  confirm the workflow, and check Worker logs (`wrangler tail`) at :17.

## Notes

- Free tier is plenty (3 GitHub API calls/hour).
- If the PAT expires, hourly runs fail with 401 in Worker logs — renew the
  secret with step 3. GitHub schedule in the workflow remains a backup; after
  this Worker is confirmed firing, change workflow cron `*/5 * * * *` back to
  hourly `17 * * * *`.
