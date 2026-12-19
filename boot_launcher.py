# 天气钟启动引导：编译后的主程序在 app.mpy（省 RAM，避免启动时编译大文件导致内存碎片）
import gc
gc.collect()
try:
    import app
except Exception as e:
    import sys
    print("[FATAL]", e)
    sys.print_exception(e)
