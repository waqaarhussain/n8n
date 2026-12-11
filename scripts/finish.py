from pathlib import Path
import sys
values = dict(line.split('=', 1) for line in Path('.env').read_text().splitlines() if '=' in line)
restored='--restored' in sys.argv
print('\n'+('Restored. Open ' if restored else 'Installed. Open ')+values['N8N_PUBLIC_URL']+(' and sign in with your existing n8n account.' if restored else ' and create your n8n owner account.'))
if values['N8N_PROTOCOL'] == 'http':
    print('From your computer: ssh -L 5678:127.0.0.1:5678 YOUR_SSH_USER@YOUR_SERVER')
if restored:
    print('Saved workflows, users, credentials, config, SSH keys and delivery/deduplication state were restored.')
    print('Check publication state and test one school email. Keep the old instance stopped.')
    print('After an IP change: review VPS inventory/SSH credentials, then run sudo vps-manage and republish weekly updates.')
else:
    print('Then run: sudo school-import (choose your calendar by number)')
    print('Open the imported workflow, verify the imported iCloud alias, test once, then publish.')
print('The imported workflow filters the saved forwarding alias. See README.md.')
print('Update: sudo update-live (or sudo n8n-live update if another project already owns update-live).')
print('Reconfigure iCloud/AI: n8n-setup')
print('Read-only iCloud check: n8n-live check-icloud')

print('Telegram settings restored; check sudo n8n-live telegram-status.' if restored else 'Telegram failure alerts: sudo telegram (choose workflows; all start OFF).')
