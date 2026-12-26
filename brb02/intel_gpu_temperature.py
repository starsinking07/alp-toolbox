"""Read the selected Intel integrated GPU through WDDM when LHM has no reading."""
import ctypes as ct
from urllib.parse import unquote


class _OpenAdapter(ct.Structure):
    _fields_ = [('name', ct.c_wchar_p), ('handle', ct.c_uint32),
                ('luid_low', ct.c_uint32), ('luid_high', ct.c_int32)]


class _AdapterPerfData(ct.Structure):
    _fields_ = [
        ('physical_adapter_index', ct.c_uint32),
        ('memory_frequency', ct.c_uint64),
        ('max_memory_frequency', ct.c_uint64),
        ('max_memory_frequency_oc', ct.c_uint64),
        ('memory_bandwidth', ct.c_uint64),
        ('pcie_bandwidth', ct.c_uint64),
        ('fan_rpm', ct.c_uint32),
        ('power', ct.c_uint32),
        ('temperature', ct.c_uint32),
        ('power_state_override', ct.c_ubyte),
    ]


class _QueryAdapter(ct.Structure):
    _fields_ = [('handle', ct.c_uint32), ('type', ct.c_int32),
                ('data', ct.c_void_p), ('size', ct.c_uint32)]


class _CloseAdapter(ct.Structure):
    _fields_ = [('handle', ct.c_uint32)]


_ADAPTER_PERFDATA = 62  # KMTQAITYPE_ADAPTERPERFDATA, Windows SDK d3dkmthk.h.
_IDENTIFIER_PREFIX = '/gpu-intel-integrated/'


def read_temperature(identifier: str) -> tuple[float | None, str]:
    """Use LHM's escaped display interface ID to query the same adapter."""
    if not identifier.startswith(_IDENTIFIER_PREFIX):
        return None, 'not_intel_integrated'
    device_path = unquote(identifier[len(_IDENTIFIER_PREFIX):])
    if not device_path.startswith('\\\\?\\PCI#') or 'VEN_8086&' not in device_path.upper():
        return None, 'unsupported_interface'
    try:
        gdi = ct.WinDLL('gdi32.dll', winmode=0x800)
        open_adapter = gdi.D3DKMTOpenAdapterFromDeviceName
        query_adapter = gdi.D3DKMTQueryAdapterInfo
        close_adapter = gdi.D3DKMTCloseAdapter
        for function, structure in ((open_adapter, _OpenAdapter),
                                    (query_adapter, _QueryAdapter),
                                    (close_adapter, _CloseAdapter)):
            function.argtypes = [ct.POINTER(structure)]
            function.restype = ct.c_int32

        adapter = _OpenAdapter(device_path)
        status = open_adapter(ct.byref(adapter))
        if status != 0:
            return None, f'open_0x{status & 0xffffffff:08x}'
        try:
            data = _AdapterPerfData()
            query = _QueryAdapter(adapter.handle, _ADAPTER_PERFDATA, ct.addressof(data), ct.sizeof(data))
            status = query_adapter(ct.byref(query))
            if status != 0:
                return None, f'query_0x{status & 0xffffffff:08x}'
            temperature = data.temperature / 10
            if 1 < temperature < 120:
                return temperature, 'wddm'
            return None, 'driver_no_temperature'
        finally:
            close_adapter(ct.byref(_CloseAdapter(adapter.handle)))
    except (AttributeError, OSError):
        return None, 'wddm_unavailable'
