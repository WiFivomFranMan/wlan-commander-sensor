"""Physical-panel enrollment; never publish its secret through a LAN endpoint."""
import ipaddress
import json
import re
import socket
import subprocess

from PIL import Image, ImageDraw, ImageFont
import qrcode

import wc_identity


def setup_url(code, host):
    if not isinstance(code, str) or not re.fullmatch(r'[A-Z2-7]{26}', code):
        raise ValueError('invalid setup code')
    # Only a literal local IPv4 address or this device's mDNS name. Never a URL,
    # path, port, or caller-supplied remote redirect.
    try:
        address = ipaddress.IPv4Address(host)
        if address.is_loopback or address.is_unspecified or address.is_multicast:
            raise ValueError('invalid device address')
    except ipaddress.AddressValueError:
        if not re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.local', host):
            raise ValueError('invalid device hostname')
    # Fragments are not sent in the HTTPS request or Referer. The console
    # consumes and removes this one before making its API requests.
    return 'https://' + host + '/#setup=' + code


def device_host():
    try:
        result = subprocess.run(['ip', '-j', '-4', 'addr', 'show'], check=True,
                                capture_output=True, text=True, timeout=2)
        interfaces = json.loads(result.stdout)
        # Prefer Ethernet; the scanning phone must be on the same reachable LAN.
        # usb0 is a fallback for a phone physically attached to the USB gadget.
        interfaces.sort(key=lambda value: (0 if value['ifname'].startswith(('eth', 'en'))
                                           else 2 if value['ifname'] == 'usb0' else 1,
                                           value['ifname']))
        for interface in interfaces:
            if interface['ifname'] == 'lo' or interface.get('operstate') not in ('UP', 'UNKNOWN'):
                continue
            for address in interface.get('addr_info', []):
                if address.get('family') == 'inet' and address.get('scope') == 'global':
                    host = address['local']
                    # Apply the same literal address guards before using it.
                    setup_url('A' * 26, host)
                    return host
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    return socket.gethostname().split('.')[0] + '.local'


def render(code, host, size=(128, 128), mode='RGB', code_only=False):
    """Use whole-pixel modules and a four-module quiet zone; never shrink a QR."""
    width, height = size
    image = Image.new('RGB', size, 'black')
    draw = ImageDraw.Draw(image)
    if code is None:
        lines = ['Setup complete', 'Use your password', 'to sign in.']
    elif code_only:
        setup_url(code, host)
        # Three short rows make all 26 characters readable on the Pro/R4's
        # 128px panel. Line breaks are visual grouping, not part of the code.
        rows = [code[:9], code[9:18], code[18:]]
        available_height = height - 30
        gap = min(8, max(2, available_height // 12))
        for font_size in range(20, 7, -1):
            font = None
            for path in (
                '/opt/wlanpi-fpms/share/fpms/fonts/DejaVuSansMono-Bold.ttf',
                '/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf',
            ):
                try:
                    font = ImageFont.truetype(path, font_size)
                    break
                except OSError:
                    continue
            if font is None:
                font = ImageFont.load_default(size=font_size)
            bounds = [draw.textbbox((0, 0), row, font=font, anchor='lt') for row in rows]
            row_height = max(box[3] - box[1] for box in bounds)
            block_height = len(rows) * row_height + (len(rows) - 1) * gap
            if max(box[2] - box[0] for box in bounds) <= width - 8 and block_height <= available_height:
                break
        draw.text((3, 2), 'One-time code', fill='white')
        top = 16 + max(0, (available_height - block_height) // 2)
        for index, (row, box) in enumerate(zip(rows, bounds)):
            left = (width - (box[2] - box[0])) // 2
            draw.text((left, top + index * (row_height + gap)), row,
                      font=font, anchor='lt', fill='white')
        draw.text((3, height - 12), 'Use USB or browser', fill='white')
        return image.convert(mode)
    else:
        url = setup_url(code, host)
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,
                           box_size=1, border=4)
        qr.add_data(url)
        qr.make(fit=True)
        modules = len(qr.get_matrix())
        scale = min(width, max(0, height - 26)) // modules
        if scale < 2:
            # A dense one-pixel QR is unreliable on a physical screen. Keep the
            # code readable instead, and keep the dedicated Code menu available.
            return render(code, host, size, mode, code_only=True)
        qr.box_size = scale
        bitmap = qr.make_image(fill_color='black', back_color='white').convert('RGB')
        image.paste(bitmap, ((width - bitmap.width) // 2, 13))
        draw.text((3, 0), 'Scan to set up', fill='white')
        draw.text((3, height - 12), 'Same LAN / USB', fill='white')
        return image.convert(mode)
    for index, line in enumerate(lines):
        draw.text((3, 3 + index * 14), line, fill='white')
    return image.convert(mode)


def show(g_vars, code_only=False, required_only=False):
    # Always re-read claim state. No persisted QR file, secret log, or cached
    # image survives claim. The normal FPMS dispatcher refreshes every 2s.
    try:
        code = wc_identity.setup_code()
    except (OSError, ValueError, KeyError):
        return False
    if required_only and code is None:
        return False
    from fpms.modules.constants import PAGE_WIDTH, PAGE_HEIGHT, DISPLAY_MODE
    import fpms.modules.wlanpi_oled as oled
    g_vars['drawing_in_progress'] = True
    try:
        image = render(code, device_host(), (PAGE_WIDTH, PAGE_HEIGHT), DISPLAY_MODE, code_only)
        g_vars['display_state'] = 'page'
        g_vars['image'] = image
        g_vars['draw'] = ImageDraw.Draw(image)
        # Do not set result_cache: claim must replace an open QR with the
        # configured screen without requiring a button press or reboot.
        g_vars['result_cache'] = False
        oled.drawImage(image)
        return True
    finally:
        g_vars['drawing_in_progress'] = False


def menu(g_vars):
    # Plain nested functions preserve the upstream function-based dispatcher.
    def qr():
        show(g_vars)

    def code():
        show(g_vars, code_only=True)

    return {'name': 'Setup', 'action': [
        {'name': 'Scan QR', 'action': qr}, {'name': 'Setup code', 'action': code}]}
