# rclone Custom Google OAuth Client ID (Deferred — Do Before April 1, 2027)

## Why
`rclone` warns on every `gdrive:` operation:

> `This remote uses rclone's shared Google Drive client_id, which will be heavily rate limited from 1st April 2027.`

Creating your own free personal OAuth Client ID gives your backups their own dedicated Drive API quota instead of sharing the global default client. No Google Cloud billing card, servers, or paid storage are required.

## Values Needed
1. **OAuth Client ID** (`1234567890-xxxx.apps.googleusercontent.com`)
2. **OAuth Client Secret** (`GOCSPX-...`)

## Steps (~2 minutes)
1. Open [Google Cloud Console](https://console.cloud.google.com/) signed in as the Google account that owns your `gdrive:` remote.
2. Create a new project (e.g., `rclone-gdrive`) and select it.
3. Go to **APIs & Services → Library**, search for **Google Drive API**, and click **Enable**.
4. Go to **APIs & Services → Google Auth Platform / OAuth consent screen**:
   - Audience / User type: **External**
   - App name: `rclone` (enter your Gmail for support & developer contact emails)
   - Save through the wizard.
   - Under **Audience**, either click **Publish app** (avoids 7-day refresh-token expiry; no Google verification required for personal single-user use — just click *Advanced → Go to rclone (unsafe)* once during reconnect) **or** add your Gmail as a **Test user**.
5. Go to **APIs & Services → Credentials → + Create Credentials → OAuth client ID**:
   - Application type: **Desktop app**
   - Name: `rclone-devbox`
   - Click **Create** and copy the **Client ID** and **Client Secret**.

## Apply to `rclone`
```bash
rclone config update gdrive client_id='<CLIENT_ID>' client_secret='<CLIENT_SECRET>'
rclone config reconnect gdrive:
rclone about gdrive:
```

Reference: https://rclone.org/drive/#making-your-own-client-id
