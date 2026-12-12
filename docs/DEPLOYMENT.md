# Deployment: GitHub and Portainer

How the project gets from your computer to the server and how to update it. The recommended route is:

1. Push the project to GitHub.
2. GitHub builds the container image automatically (`.github/workflows/docker-image.yml`) and publishes it at
   `ghcr.io/<your-github-name>/twinspires-proxy`.
3. Portainer pulls that image and runs it as a stack (`docker-compose.portainer.yml`).

Your settings, the signed-in browser profile and logos live in a data folder **on the server**. That folder is never in
GitHub and survives every update.

---

## 1. Put the project on GitHub

You can make the repository public. Nothing secret is in the code: passwords, the TwinSpires session and settings
are only ever in the server's data folder, which `.gitignore` excludes. The default settings mention a LAN address
(`192.168.200.44`); that is harmless, but you can change it in `app/core.py` if you prefer.

With **GitHub Desktop** on Windows:

1. Unzip the project into an empty folder.
2. *File -> Add local repository*, choose the folder. GitHub Desktop offers to create a repository: accept.
3. Commit everything to `main` with a summary such as `Race Channels 2.0.0`.
4. *Publish repository*. Name it `twinspires-proxy`. Untick "Keep this code private" if you want it public.

With the **command line** instead:

```bash
cd twinspires-proxy
git init -b main
git add .
git commit -m "Race Channels 2.0.0"
git remote add origin https://github.com/<your-github-name>/twinspires-proxy.git
git push -u origin main
```

## 2. Let GitHub build the image

The push starts the **Build image** workflow (repository -> *Actions* tab). It takes about 5 to 10 minutes the first time
and 1 to 3 minutes afterwards. When it is green:

1. Open your GitHub profile -> *Packages* -> `twinspires-proxy`.
2. *Package settings* -> *Change visibility* -> **Public**. (A public package lets Portainer pull it with no login.
   If you keep it private, add a registry in Portainer: *Registries -> Add registry -> Custom*, URL `ghcr.io`, your
   GitHub name, and a personal access token with the `read:packages` scope as the password.)

The image is published as:

| Tag | Meaning |
|---|---|
| `latest` | The newest build of `main` |
| `2.0.0` (and so on) | A version you tagged (`v2.0.0`) |
| `sha-abc1234` | One exact commit, useful for rolling back |

## 3. Create the stack in Portainer

1. *Stacks -> Add stack*. Name it `twinspires-proxy`.
2. Build method **Repository**:
   - Repository URL: `https://github.com/<your-github-name>/twinspires-proxy`
   - Repository reference: `refs/heads/main`
   - Compose path: `docker-compose.portainer.yml`
3. *Environment variables* (Advanced mode lets you paste them):

   ```
   IMAGE=ghcr.io/<your-github-name-in-lower-case>/twinspires-proxy:latest
   DATA_PATH=/mnt/user/appdata/twinspires-proxy
   VNC_PASSWORD=pick-a-real-password
   ```

   `DATA_PATH` must be an **absolute** folder on the server. If you already ran the app, point it at the existing
   `data` folder (the one holding `config.json` and `profile/`) so your settings and sign-in carry over.
4. Optional: tick **Automatic updates** -> *Polling*, every 5 minutes, and **Re-pull image**. Portainer then redeploys
   by itself when you push a change.
5. *Deploy the stack*.

Then open `http://<server>:9198`, go to **Settings** and sign in to TwinSpires by hand (see the README).

### Moving an existing install

If the app currently runs from a folder with `docker compose`:

```bash
cd /path/to/twinspires-proxy
docker compose down                       # stop the old container (the data folder is kept)
```

Use that folder's `data` path (for example `/path/to/twinspires-proxy/data`) as `DATA_PATH` in Portainer.

## Updating

1. Commit and push on your computer.
2. Wait for the *Build image* workflow to go green.
3. In Portainer: open the stack -> **Pull and redeploy** (tick "Re-pull image"). With automatic updates on, this
   happens by itself.
4. Press Ctrl+F5 on the web page so the browser does not show the old page.

To make a numbered release, add a section at the top of `app/CHANGELOG.md`, commit, then tag the commit `v2.0.1`
(GitHub Desktop: *History*, right-click the commit, *Create Tag*, then *Push*). The image gets that version tag too.

## Rolling back

In Portainer, edit the stack's `IMAGE` variable to an older tag (for example `ghcr.io/<you>/twinspires-proxy:sha-abc1234`
or `:2.0.0`) and redeploy. Or, in GitHub Desktop, revert the bad commit and push; the next build replaces `latest`.
The data folder is untouched either way.

## Building on the server instead (no GitHub Actions)

`docker-compose.yml` builds the image from the folder it sits in:

```bash
git clone https://github.com/<your-github-name>/twinspires-proxy.git
cd twinspires-proxy
VNC_PASSWORD=pick-a-real-password DATA_PATH=/mnt/user/appdata/twinspires-proxy docker compose up -d --build
```

After pulling new code, always use `--build`; a plain `up -d` starts the old code.

## What lives where

| Place | Contains | In git? |
|---|---|---|
| Repository | The code, Dockerfile, compose files, workflow, docs | Yes |
| `DATA_PATH` on the server | `config.json` (settings and passwords), `profile/` (TwinSpires browser profile), `session.json` (saved sign-in cookies), logos, track registry, diagnostics | **No** |

Back up the data folder (at least `config.json`, `profile/` and `session.json`) before moving the project. Losing
them only means signing in to TwinSpires and entering settings again.

## Checking that an update worked

- The version badge in the page header shows the new number.
- Portainer shows the container as **healthy** after about two minutes.
- The Dashboard shows "Browser view: ready" and, after the first check, the TwinSpires sign-in state.
- `docker logs twinspires-proxy` (or the Logs button in Portainer) shows no errors at start-up.
