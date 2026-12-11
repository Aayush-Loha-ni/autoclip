// Every 12 hours (00:17/12:17 UTC): if upstream main has commits not yet in
// the fork branch, dispatch
// the fork's "Fork Upstream Sync" workflow. The workflow itself re-checks
// (ancestor check) and builds/releases only on a real merge.
const UPSTREAM = "zhouxiaoka/autoclip";
const FORK = "Aayush-Loha-ni/autoclip";
const FORK_BRANCH = "youtube-graft-main";
const WORKFLOW = "fork-upstream-sync.yml";
const GH = "https://api.github.com";

// Read a branch tip via git-upload-pack: no REST rate limit (unauthenticated
// REST from Cloudflare's shared egress IPs returns 403).
async function gitSha(repo, branch) {
  const r = await fetch(`https://github.com/${repo}.git/info/refs?service=git-upload-pack`, {
    headers: { "User-Agent": "autoclip-fork-sync" },
  });
  if (!r.ok) throw new Error(`info/refs ${repo} -> ${r.status}`);
  const text = await r.text();
  const m = text.match(new RegExp(`([0-9a-f]{40}) refs/heads/${branch}`));
  if (!m) throw new Error(`branch ${branch} not found in ${repo}`);
  return m[1];
}

async function ghJson(path, token) {
  const r = await fetch(`${GH}${path}`, {
    headers: {
      "User-Agent": "autoclip-fork-sync",
      Accept: "application/vnd.github+json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
  });
  if (!r.ok) throw new Error(`GET ${path} -> ${r.status}`);
  return r.json();
}

export default {
  async scheduled(event, env) {
    if (!env.GH_DISPATCH_PAT) throw new Error("GH_DISPATCH_PAT secret not set");
    const upSha = await gitSha(UPSTREAM, "main");
    const forkSha = await gitSha(FORK, FORK_BRANCH);

    // status "ahead" (base..head) = upstream fully contained in fork -> skip.
    const cmp = await ghJson(`/repos/${FORK}/compare/${upSha}...${forkSha}`, env.GH_DISPATCH_PAT);
    if (cmp.status === "ahead") {
      console.log(`upstream ${upSha.slice(0, 8)} already in fork; skip`);
      return;
    }
    console.log(`upstream ${upSha.slice(0, 8)} not in fork (${cmp.status}); dispatching`);

    if (!env.GH_DISPATCH_PAT) throw new Error("GH_DISPATCH_PAT secret not set");
    const r = await fetch(
      `${GH}/repos/${FORK}/actions/workflows/${WORKFLOW}/dispatches`,
      {
        method: "POST",
        headers: {
          "User-Agent": "autoclip-fork-sync",
          Accept: "application/vnd.github+json",
          Authorization: `Bearer ${env.GH_DISPATCH_PAT}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref: FORK_BRANCH }),
      },
    );
    console.log(`dispatch -> ${r.status}`);
    if (!r.ok) throw new Error(`dispatch failed: ${r.status} ${(await r.text()).slice(0, 200)}`);
  },

  async fetch() {
    return new Response("autoclip-fork-sync ok\n");
  },
};
