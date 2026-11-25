# pairwise-coyote-jump-buffer

## 领域

游戏、图形与多媒体

## 主题

平台跳跃土狼时间与单向平台

## 说明

接触持续性判定、物理步输入缓冲、单向平台相位。

初始状态下 `gameplay/platformer_jump.py` 中所有函数抛出 `NotImplementedError`，测试全部失败。
修复实现后运行：

```bash
python -m pytest -q
```

期望全部通过。
