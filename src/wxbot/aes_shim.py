"""pycryptodome 兼容层：用 ctypes 调 OpenSSL libcrypto 实现 AES-CBC/ECB 解密。
仅实现本项目用到的 API：AES.new(key, mode, iv).decrypt(data)
"""
import ctypes
import ctypes.util

MODE_ECB = 1
MODE_CBC = 2

_lib = None


def _load():
    global _lib
    if _lib is not None:
        return _lib
    names = ["libcrypto.so.3", "libcrypto.so.1.1", "libcrypto.so"]
    last = None
    for n in names:
        try:
            _lib = ctypes.CDLL(n)
            break
        except OSError as e:
            last = e
    if _lib is None:
        p = ctypes.util.find_library("crypto")
        if p:
            _lib = ctypes.CDLL(p)
    if _lib is None:
        raise OSError("libcrypto not found: %s" % last)

    _lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
    _lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
    for fn in ("EVP_aes_128_cbc", "EVP_aes_192_cbc", "EVP_aes_256_cbc",
               "EVP_aes_128_ecb", "EVP_aes_192_ecb", "EVP_aes_256_ecb"):
        getattr(_lib, fn).restype = ctypes.c_void_p
    _lib.EVP_DecryptInit_ex.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    _lib.EVP_CIPHER_CTX_set_padding.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _lib.EVP_DecryptUpdate.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                       ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int]
    _lib.EVP_DecryptFinal_ex.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                         ctypes.POINTER(ctypes.c_int)]
    return _lib


class _Cipher:
    def __init__(self, key, mode, iv=None):
        lib = _load()
        if len(key) not in (16, 24, 32):
            raise ValueError("bad key length %d" % len(key))
        bits = len(key) * 8
        if mode == MODE_CBC:
            if iv is None or len(iv) != 16:
                raise ValueError("CBC needs 16-byte iv")
            self._fn = getattr(lib, "EVP_aes_%d_cbc" % bits)()
        elif mode == MODE_ECB:
            self._fn = getattr(lib, "EVP_aes_%d_ecb" % bits)()
            iv = None
        else:
            raise ValueError("unsupported mode")
        self._lib = lib
        self._key = key
        self._iv = iv

    def decrypt(self, data):
        lib = self._lib
        ctx = lib.EVP_CIPHER_CTX_new()
        if not ctx:
            raise MemoryError("EVP_CIPHER_CTX_new failed")
        try:
            if lib.EVP_DecryptInit_ex(ctx, self._fn, None, self._key, self._iv) != 1:
                raise ValueError("EVP_DecryptInit_ex failed")
            lib.EVP_CIPHER_CTX_set_padding(ctx, 0)
            n = len(data)
            out = ctypes.create_string_buffer(n + 32)
            outl = ctypes.c_int(0)
            if lib.EVP_DecryptUpdate(ctx, out, ctypes.byref(outl), data, n) != 1:
                raise ValueError("EVP_DecryptUpdate failed")
            total = outl.value
            finl = ctypes.c_int(0)
            fin = ctypes.create_string_buffer(32)
            if lib.EVP_DecryptFinal_ex(ctx, fin, ctypes.byref(finl)) != 1:
                raise ValueError("EVP_DecryptFinal_ex failed")
            return out.raw[:total] + fin.raw[:finl.value]
        finally:
            lib.EVP_CIPHER_CTX_free(ctx)


class _AESModule:
    MODE_ECB = MODE_ECB
    MODE_CBC = MODE_CBC
    block_size = 16

    @staticmethod
    def new(key, mode, iv=None):
        return _Cipher(key, mode, iv)


AES = _AESModule()
