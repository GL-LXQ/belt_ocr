"""Modbus RTU 客户端。"""

from __future__ import annotations

import logging
import sys

from pymodbus.client import AsyncModbusSerialClient
from pymodbus.exceptions import ConnectionException, ModbusException


logger = logging.getLogger(__name__)


class ModbusClient:
    """提供 Modbus RTU 连接和离散输入读取功能。"""

    def __init__(
        self,
        serial_port: str,
        baudrate: int = 9600,
        parity: str = "N",
        stopbits: int = 1,
        bytesize: int = 8,
        unit_id: int = 1,
        timeout: float = 0.5,
    ) -> None:
        """初始化 Modbus RTU 客户端。

        Args:
            serial_port: RTU 串口名称。
            baudrate: 串口波特率。
            parity: 串口校验方式。
            stopbits: 停止位数量。
            bytesize: 数据位数量。
            unit_id: Modbus 设备地址。
            timeout: 请求超时时间，单位为秒。

        Returns:
            返回示例：
                None  # 串口参数与设备地址已登记，尚未创建客户端和连接
        """
        # 登记串口通信参数。
        self.serial_port = serial_port
        self.baudrate = baudrate
        self.parity = parity
        self.stopbits = stopbits
        self.bytesize = bytesize

        # 登记 Modbus 设备地址与请求超时时间。
        self.unit_id = unit_id
        self.timeout = timeout

        # 初始化串口客户端对象与连接状态空位。
        self._client: AsyncModbusSerialClient | None = None
        self._connected = False

    def _create_client(self) -> AsyncModbusSerialClient:
        """创建 Modbus RTU 串口客户端。

        Args:
            无外部参数。

        Returns:
            返回示例：
                AsyncModbusSerialClient  # 使用当前串口配置创建、尚未连接的客户端
        """
        # 关闭请求重试和后台重连，连续无响应的断开时机由 IO 监听决定。
        client = AsyncModbusSerialClient(
            port=self.serial_port,
            baudrate=self.baudrate,
            parity=self.parity,
            stopbits=self.stopbits,
            bytesize=self.bytesize,
            timeout=self.timeout,
            retries=0,
            reconnect_delay=0,
        )
        client.set_max_no_responses(sys.maxsize)
        return client

    async def connect(self) -> bool:
        """创建客户端并连接 Modbus 设备。

        Args:
            无外部参数。

        Returns:
            返回示例：
                True  # 串口客户端已建立连接
                False  # 串口客户端未报告已连接
        """
        # 复位上次连接状态并创建串口客户端。
        self._connected = False
        self._client = self._create_client()

        # 发起连接并读取客户端上报的连接状态。
        await self._client.connect()
        self._connected = bool(self._client.connected)

        # 客户端未报告已连接时视为连接失败。
        if not self._connected:
            await self.disconnect()
            logger.debug("Modbus串口连接失败，设备未报告已连接，端口：%s，设备地址：%s", self.serial_port, self.unit_id)
            return False

        # 记录连接成功的串口名称。
        logger.debug("Modbus连接成功，%s，设备地址%s", self.serial_port, self.unit_id)
        return True

    async def disconnect(self) -> None:
        """关闭 Modbus RTU 连接。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 串口客户端已关闭并释放，本机连接状态已复位
        """
        # 关闭已创建的串口客户端。
        if self._client is not None:
            self._client.close()

        # 释放客户端对象并复位连接状态。
        self._client = None
        self._connected = False

    async def read_discrete_inputs(self, address: int, count: int = 1) -> list[bool] | None:
        """读取 Modbus FC02 离散输入。

        Args:
            address: 离散输入起始地址。
            count: 要读取的输入数量。

        Returns:
            返回示例：
                None  # 连接或读取发生通信异常、响应异常、状态数量不足
                [True, False]  # 自起始地址开始的各离散输入状态
        """
        try:
            # 读取前确保客户端已连接。
            if not await self._ensure_connected():
                return None

            # 按设备地址读取离散输入。
            result = await self._client.read_discrete_inputs(address=address, count=count, device_id=self.unit_id)

            # 响应为异常帧时放弃本次结果。
            if result.isError():
                logger.debug("IO读取失败，起始地址：%s，数量：%s，设备地址：%s", address, count, self.unit_id)
                return None

            # 响应数量不足时放弃本次结果。
            if len(result.bits) < count:
                logger.debug("IO响应数量不足，起始地址：%s，需要 %s 个，设备地址：%s", address, count, self.unit_id)
                return None

            # 按请求数量返回输入状态列表。
            return list(result.bits[:count])

        except (OSError, ModbusException) as error:
            # 请求超时也属于 OSError；只在串口失效或底层已断开时立即释放。
            connection_error = isinstance(error, ConnectionException) or (
                isinstance(error, OSError) and not isinstance(error, TimeoutError)
            )
            if connection_error or (self._client is not None and not self._client.connected):
                await self.disconnect()
            logger.debug("IO读取失败，起始地址：%s，数量：%s，设备地址：%s，原因：%s", address, count, self.unit_id, error)
            return None

    async def _ensure_connected(self) -> bool:
        """确保当前存在有效的 Modbus RTU 连接。

        Args:
            无外部参数。

        Returns:
            返回示例：
                True  # 现有连接仍有效，或重新连接成功
                False  # 重新连接失败
        """
        # 复用仍在线的客户端，关闭失效客户端后再连接。
        if self._client is not None:
            if self._connected and self._client.connected:
                return True
            await self.disconnect()

        # 重新建立连接。
        return await self.connect()
