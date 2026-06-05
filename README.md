# Proxmox File Manager

Clean copy outside the macOS `Documents` folder.

## Features

- Connect to Proxmox or Linux over SSH/SFTP
- Browse local files and remote files side by side
- Upload and download by button or by dragging between panes
- Optional Finder file-drop support when `tkinterdnd2` is installed
- Edit remote text files inside the app
- Open remote files in your local editor and auto-upload on save
- Create folder, rename, and delete remote files
- Retry failed transfers automatically

## Start

```bash
cd ~/dev/proxmox_file_manager
./run.command
```

## Important

- Use SSH port `22`, not Proxmox web port `8006`
- The original copy under `Documents` appears to have filesystem timeout issues
