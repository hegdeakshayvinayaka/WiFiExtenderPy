Place static assets here (application icon, screenshots, generated QR PNGs).

The application does not require any file in this directory to run — it renders
a fallback tray icon programmatically and generates QR codes in memory. This
folder is provided as the conventional home for:

  - icon.png            Optional custom tray/window icon.
  - screenshot.png      For the README / project page.
  - wifi-qr.png         Written here if you call qr.save_qr(profile, path).
