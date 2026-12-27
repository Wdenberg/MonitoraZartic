# -*- coding: utf-8 -*-
"""Servico do Windows direto pela API (ctypes): executar, consultar e parar."""
import ctypes
import os
import threading
import time
import traceback
from ctypes import wintypes

PARADO, INICIANDO, PARANDO, RODANDO = 1, 2, 3, 4
_PROPRIO = 0x10                       # SERVICE_WIN32_OWN_PROCESS
_ACEITA = 0x1 | 0x4                   # parar + desligamento do Windows
_CMD_PARAR, _CMD_CONSULTAR, _CMD_DESLIGAR = 1, 4, 5

_adv = ctypes.WinDLL("advapi32", use_last_error=True)


class _Status(ctypes.Structure):
    _fields_ = [(nome, wintypes.DWORD) for nome in
                ("tipo", "estado", "aceita", "erro", "erro_proprio", "ponto", "espera")]


_Tratador = ctypes.WINFUNCTYPE(wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p)
_Principal = ctypes.WINFUNCTYPE(None, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR))


class _Entrada(ctypes.Structure):
    _fields_ = [("nome", wintypes.LPWSTR), ("funcao", _Principal)]


_adv.StartServiceCtrlDispatcherW.argtypes = [ctypes.POINTER(_Entrada)]
_adv.RegisterServiceCtrlHandlerExW.argtypes = [wintypes.LPCWSTR, _Tratador, ctypes.c_void_p]
_adv.RegisterServiceCtrlHandlerExW.restype = wintypes.HANDLE
_adv.SetServiceStatus.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Status)]
_adv.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
_adv.OpenSCManagerW.restype = wintypes.HANDLE
_adv.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
_adv.OpenServiceW.restype = wintypes.HANDLE
_adv.QueryServiceStatus.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Status)]
_adv.ControlService.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(_Status)]
_adv.StartServiceW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p]
_adv.ChangeServiceConfigW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                      wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.LPCWSTR,
                                      wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR]
_adv.CloseServiceHandle.argtypes = [wintypes.HANDLE]


def executar(nome, funcao):
    """Roda `funcao` como o servico `nome` ate o Windows mandar parar.

    Se a funcao terminar ou falhar, o processo morre sem avisar PARADO: o Windows
    entende como falha e aplica a politica de reinicio.
    """
    parar = threading.Event()
    canal = [None]

    def informar(estado, espera=0):
        status = _Status(_PROPRIO, estado, _ACEITA if estado == RODANDO else 0, 0, 0, 0, espera)
        _adv.SetServiceStatus(canal[0], ctypes.byref(status))

    def tratar(comando, _tipo, _dados, _contexto):
        if comando in (_CMD_PARAR, _CMD_DESLIGAR):
            informar(PARANDO, 5000)
            parar.set()
            return 0
        return 0 if comando == _CMD_CONSULTAR else 120   # ERROR_CALL_NOT_IMPLEMENTED

    def trabalhar():
        try:
            funcao()
            print("O servico terminou sozinho", flush=True)
        except BaseException:   # inclui SystemExit
            traceback.print_exc()
        os._exit(1)

    tratador = _Tratador(tratar)

    def principal(_quantidade, _argumentos):
        canal[0] = _adv.RegisterServiceCtrlHandlerExW(nome, tratador, None)
        informar(INICIANDO, 10000)
        threading.Thread(target=trabalhar, daemon=True).start()
        informar(RODANDO)
        parar.wait()
        print("Servico parado pelo Windows", flush=True)
        informar(PARADO)

    tabela = (_Entrada * 2)(_Entrada(nome, _Principal(principal)), _Entrada(None, _Principal()))
    if not _adv.StartServiceCtrlDispatcherW(tabela):
        print("Este comando so funciona iniciado pelo Windows (erro %d)" % ctypes.get_last_error(), flush=True)
        os._exit(1)
    os._exit(0)   # a thread de trabalho pode estar no meio de uma espera


def _com_servico(nome, acesso, acao, padrao):
    gerente = _adv.OpenSCManagerW(None, None, 0x1)
    if not gerente:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        servico = _adv.OpenServiceW(gerente, nome, acesso)
        if not servico:
            erro = ctypes.get_last_error()
            if erro == 1060:   # nao existe
                return padrao
            raise ctypes.WinError(erro)
        try:
            return acao(servico)
        finally:
            _adv.CloseServiceHandle(servico)
    finally:
        _adv.CloseServiceHandle(gerente)


def estado(nome):
    """PARADO/INICIANDO/PARANDO/RODANDO, ou None se o servico nao existe."""
    def consultar(servico):
        status = _Status()
        if not _adv.QueryServiceStatus(servico, ctypes.byref(status)):
            raise ctypes.WinError(ctypes.get_last_error())
        return status.estado
    return _com_servico(nome, 0x4, consultar, None)


def mudar_comando(nome, comando):
    """Troca a linha de comando de um servico que ja existe; conta e inicio continuam iguais."""
    manter = 0xFFFFFFFF   # SERVICE_NO_CHANGE

    def mudar(servico):
        if not _adv.ChangeServiceConfigW(servico, manter, manter, manter, comando, None, None, None,
                                         None, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    _com_servico(nome, 0x2, mudar, None)


def _esperar(nome, desejado, segundos):
    fim = time.monotonic() + segundos
    while estado(nome) != desejado:
        if time.monotonic() > fim:
            return False
        time.sleep(0.2)
    return True


def parar(nome, segundos=20):
    if estado(nome) in (None, PARADO):
        return True
    _com_servico(nome, 0x20, lambda s: _adv.ControlService(s, _CMD_PARAR, ctypes.byref(_Status())), None)
    return _esperar(nome, PARADO, segundos)


def iniciar(nome, segundos=20):
    if estado(nome) == RODANDO:
        return True
    _com_servico(nome, 0x10, lambda s: _adv.StartServiceW(s, 0, None), None)
    return _esperar(nome, RODANDO, segundos)
