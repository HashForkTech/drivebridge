**Drive Bridge 0.2.0**  
Open Google Drive from Ubuntu Files and save to it from your usual Linux apps. Drive Bridge mounts one personal Google Drive account at `~/GoogleDrive` on Ubuntu 26.04.1 LTS.   
Drive Bridge should also work on **Ubuntu 24.04 LTS**. Compatibility on that release is untested.

**Install or upgrade**  
Put `setup-drivebridge-0.2.0` and `drivebridge_0.2.0_all.deb` in the same folder. Open a terminal there and run the installer as your signed-in Ubuntu desktop user.  
```  
chmod +x setup-drivebridge-0.2.0  
 ./setup-drivebridge-0.2.0  
   
```  
The installer checks for rclone 1.68.0 or later and downloads a compatible package if needed. It tries Ubuntu’s desktop package installer first, so Ubuntu may ask you to authenticate. After installation, setup reloads your systemd user services automatically.  
Open **Drive Bridge** from the applications menu.  
**Connect for the first time**  
1. Click **Connect**. In the browser, create or choose a Google Cloud project in **Personal mode** with **Desktop app** selected. Accept Google’s policy and download the credentials JSON to **Downloads**.  
2. Drive Bridge detects the new file and opens that project’s Google Drive API page. Click **Enable** if Google offers it. If the file was saved elsewhere, use **Use a credentials file…** to select it, then click **Open Drive API settings**.  
3. Back in Drive Bridge, click **Sign in to Google Drive**. Sign in with the Google account that owns the project and approve Drive access in the browser.  
4. When the app shows **Connected**, click **Open Drive**. You can also open `~/GoogleDrive` in Files.  
**Files, uploads, and offline access**  
- **Work in Google Drive.** Open ordinary files from `~/GoogleDrive`. Drive Bridge downloads data as your app reads it. Saves upload in the background after you close the file. Check the app for pending uploads before disconnecting.  
- **Keep a file or folder offline.** Open **Choose files and folders**, select **Keep offline**, and wait for the first sync. Use **Open Offline** to edit the local copies in `~/GoogleDrive Offline`. They sync when you reconnect. If both copies changed, Drive Bridge saves the local edit under `~/.local/state/drivebridge/offline-recovery`.  
- **Keep the drive available in the background.** You can close the app window after connecting. **Start at login** is enabled on first connection and restores the mount when you sign in to Ubuntu.  
**If the drive is missing from Files**  
Open Drive Bridge and check that it shows **Connected**. Then use **Open Drive** to open the mount directly. If the connection fails, run this command from your Ubuntu desktop session to see the service status.  
```  
systemctl --user status drivebridge-mount.service drivebridge-offline.timer  
   
```  

**Licence**  
Drive Bridge is licensed under the MIT License.

**Third-party software**  
Drive Bridge uses rclone as a separate command-line tool to authorize Google Drive access, mount Drive at `~/GoogleDrive`, and transfer files for offline sync.  
rclone is licensed under the MIT License. Copyright (C) 2012 by Nick Craig-Wood. [Project website ·](https://rclone.org/ "https://rclone.org/") [Source code ·](https://github.com/rclone/rclone "https://github.com/rclone/rclone") [Full license text](https://github.com/rclone/rclone/blob/v1.76.1/COPYING "https://github.com/rclone/rclone/blob/v1.76.1/COPYING")  
