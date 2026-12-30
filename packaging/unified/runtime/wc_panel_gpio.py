"""libgpiod v2 adapter for Pro and explicitly configured R4 panels; never assume a gpiochip number."""
from pathlib import Path
import gpiod
from gpiod.line import Direction, Value


def chip_path():
    matches = []
    for candidate in sorted(Path('/dev').glob('gpiochip*')):
        with gpiod.Chip(str(candidate)) as chip:
            info = chip.get_info()
            if info.label in ('pinctrl-bcm2711', 'pinctrl-bcm2835') and info.num_lines >= 28:
                matches.append(str(candidate))
    if len(matches) != 1:
        raise RuntimeError('BCM GPIO controller is missing or ambiguous')
    return matches[0]


class DisplayGPIO:
    """The small GPIO interface luma's SPI transport consumes."""
    BCM, OUT, HIGH, LOW = 11, 0, 1, 0

    def __init__(self):
        self.requests = {}

    def setmode(self, mode):
        if mode != self.BCM:
            raise ValueError('BCM GPIO numbering required')

    def setwarnings(self, _enabled):
        pass

    def setup(self, pin, mode, initial=0):
        if pin not in (24, 25) or mode != self.OUT:
            raise ValueError('GPIO is not a Pro OLED control line')
        if pin in self.requests:
            self.output(pin, initial)
            return
        self.requests[pin] = gpiod.request_lines(chip_path(), consumer='wc-pro-oled',
            config={pin: gpiod.LineSettings(direction=Direction.OUTPUT,
                                           output_value=Value.ACTIVE if initial else Value.INACTIVE)})

    def output(self, pin, value):
        self.requests[pin].set_value(pin, Value.ACTIVE if value else Value.INACTIVE)

    def cleanup(self, pin=None):
        for number in list(self.requests) if pin is None else [pin]:
            request = self.requests.pop(number, None)
            if request:
                request.release()


def oled():
    from luma.core.interface.serial import spi
    from luma.oled.device import ssd1351
    devices = []
    for device in Path('/sys/bus/spi/devices').glob('spi*.*'):
        try:
            if b'solomon,ssd1351' in (device / 'of_node/compatible').read_bytes().split(b'\0'):
                devices.append(device.name)
        except OSError:
            pass
    if len(devices) != 1:
        raise RuntimeError('Pro display SPI device is missing or ambiguous')
    port, number = (int(value) for value in devices[0][3:].split('.'))
    transport = spi(port=port, device=number, gpio=DisplayGPIO(), gpio_DC=24, gpio_RST=25,
                    bus_speed_hz=8000000)
    return ssd1351(transport, width=128, height=128, bgr=True)


def require_r4():
    if (Path('/run/wc-board/board').read_text().strip() != 'raspberry-pi-4' or
            not Path('/run/wc-board/r4-panel').exists()):
        raise RuntimeError('explicit Pi 4 Waveshare panel profile required')


class R4Output:
    """GPIO output API consumed by the pinned upstream ST7735 driver."""
    def __init__(self, pin, active_high=True, initial_value=False):
        require_r4()
        if pin not in (24, 25, 27) or active_high is not True:
            raise ValueError('not an R4 display control line')
        self.pin = pin
        self.request = gpiod.request_lines(chip_path(), consumer='wc-r4-display',
            config={pin: gpiod.LineSettings(direction=Direction.OUTPUT,
                output_value=Value.ACTIVE if initial_value else Value.INACTIVE)})

    @property
    def value(self):
        return int(self.request.get_value(self.pin) == Value.ACTIVE)

    @value.setter
    def value(self, value):
        if value not in (0, 1):
            raise ValueError('R4 backlight supports on/off only')
        self.request.set_value(self.pin, Value.ACTIVE if value else Value.INACTIVE)

    def on(self):
        self.value = 1

    def off(self):
        self.value = 0

    def close(self):
        if self.request is not None:
            self.request.release()
            self.request = None


class R4Backlight(R4Output):
    # Upstream only sets 0% or 100%; avoid a CPU-driven PWM thread.
    def __init__(self, pin, frequency=1000):
        if pin != 24:
            raise ValueError('not the R4 backlight line')
        self.frequency = frequency
        super().__init__(pin)


def r4_spi():
    require_r4()
    import spidev
    devices = []
    for device in Path('/sys/bus/spi/devices').glob('spi*.*'):
        compatible = device / 'of_node/compatible'
        if compatible.exists() and b'wlan-commander,r4-st7735' in compatible.read_bytes().split(b'\0'):
            devices.append(device.name)
    if len(devices) != 1:
        raise RuntimeError('R4 display SPI device is missing or ambiguous')
    port, number = (int(value) for value in devices[0][3:].split('.'))
    return spidev.SpiDev(port, number)
