# Local read-only N1X telemetry (memory + thermal). No CUDA allocation, retries or stale fallback.
import atexit
import ctypes
import time

LIBRARY = '/usr/lib/wsl/lib/libnvidia-ml.so.1'
NVML_TEMPERATURE_GPU = 0
NVML_CLOCKS_EVENT_SW_THERMAL_SLOWDOWN = 0x20
NVML_CLOCKS_EVENT_HW_THERMAL_SLOWDOWN = 0x40


class NvmlError(RuntimeError):
    pass


class Memory(ctypes.Structure):
    _fields_ = [('total', ctypes.c_ulonglong), ('free', ctypes.c_ulonglong), ('used', ctypes.c_ulonglong)]


class MarginTemperature(ctypes.Structure):
    _fields_ = [('version', ctypes.c_uint), ('marginTemperature', ctypes.c_int)]


class NvmlMemory:
    def __init__(self, library=LIBRARY):
        self.lib = ctypes.CDLL(library)
        self.lib.nvmlInit_v2.argtypes = []; self.lib.nvmlInit_v2.restype = ctypes.c_int
        self.lib.nvmlShutdown.argtypes = []; self.lib.nvmlShutdown.restype = ctypes.c_int
        self.lib.nvmlDeviceGetCount_v2.argtypes = [ctypes.POINTER(ctypes.c_uint)]
        self.lib.nvmlDeviceGetCount_v2.restype = ctypes.c_int
        self.lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
        self.lib.nvmlDeviceGetHandleByIndex_v2.restype = ctypes.c_int
        self.lib.nvmlDeviceGetMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(Memory)]
        self.lib.nvmlDeviceGetMemoryInfo.restype = ctypes.c_int
        self.lib.nvmlDeviceGetTemperature.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint)]
        self.lib.nvmlDeviceGetTemperature.restype = ctypes.c_int
        if hasattr(self.lib, 'nvmlDeviceGetMarginTemperature'):
            self.lib.nvmlDeviceGetMarginTemperature.argtypes = [ctypes.c_void_p, ctypes.POINTER(MarginTemperature)]
            self.lib.nvmlDeviceGetMarginTemperature.restype = ctypes.c_int
            self._has_margin = True
        else:
            self._has_margin = False
        if hasattr(self.lib, 'nvmlDeviceGetCurrentClocksEventReasons'):
            self._clocks_fn = self.lib.nvmlDeviceGetCurrentClocksEventReasons
        elif hasattr(self.lib, 'nvmlDeviceGetCurrentClocksThrottleReasons'):
            self._clocks_fn = self.lib.nvmlDeviceGetCurrentClocksThrottleReasons
        else:
            self._clocks_fn = None
        if self._clocks_fn is not None:
            self._clocks_fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulonglong)]
            self._clocks_fn.restype = ctypes.c_int

        self.closed = True
        self.check(self.lib.nvmlInit_v2(), 'init'); self.closed = False
        try:
            count = ctypes.c_uint(); self.check(self.lib.nvmlDeviceGetCount_v2(ctypes.byref(count)), 'count')
            if count.value != 1:
                raise NvmlError('Expected one GPU; ambiguous identity')
            self.handle = ctypes.c_void_p()
            self.check(self.lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(self.handle)), 'handle')
        except Exception:
            self.close(); raise
        atexit.register(self.close)

    @staticmethod
    def check(code, op):
        if code != 0:
            raise NvmlError('NVML ' + op + ' status ' + str(code))

    def read(self):
        if self.closed:
            raise NvmlError('NVML handle closed')
        mem = Memory()
        self.check(self.lib.nvmlDeviceGetMemoryInfo(self.handle, ctypes.byref(mem)), 'memory')
        if not mem.total or mem.used > mem.total or mem.free > mem.total or mem.used + mem.free > mem.total:
            raise NvmlError('Invalid NVML memory counters')
        temp = ctypes.c_uint()
        self.check(self.lib.nvmlDeviceGetTemperature(self.handle, NVML_TEMPERATURE_GPU, ctypes.byref(temp)), 'temperature')
        if not self._has_margin:
            raise NvmlError('NVML margin temperature API unavailable')
        mt = MarginTemperature(version=(1 << 24) | ctypes.sizeof(MarginTemperature))
        self.check(self.lib.nvmlDeviceGetMarginTemperature(self.handle, ctypes.byref(mt)), 'margin_temperature')
        if self._clocks_fn is None:
            raise NvmlError('NVML clocks event reasons API unavailable')
        ev = ctypes.c_ulonglong()
        self.check(self._clocks_fn(self.handle, ctypes.byref(ev)), 'clocks_event_reasons')
        return {
            'gpu_total': mem.total,
            'gpu_used': mem.used,
            'gpu_free': mem.free,
            'gpu_temp_c': float(temp.value),
            'gpu_t_limit_c': float(mt.marginTemperature),
            'hw_thermal_slowdown': 1 if (ev.value & NVML_CLOCKS_EVENT_HW_THERMAL_SLOWDOWN) else 0,
            'sw_thermal_slowdown': 1 if (ev.value & NVML_CLOCKS_EVENT_SW_THERMAL_SLOWDOWN) else 0,
            'thermal_valid': 1,
        }

    def close(self):
        if not self.closed:
            self.closed = True
            self.lib.nvmlShutdown()
