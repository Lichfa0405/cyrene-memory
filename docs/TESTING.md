# 离线回归：只使用合成数据

从本插件的仓库根目录运行，使用 Python 3.12 和独立虚拟环境。安装需要能访问公开依赖；测试本身不需要 AstrBot 实例、账号、模型密钥或现有数据库。

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install pytest==9.2.0 \
  "cyrene-mind @ git+https://github.com/Lichfa0405/cyrene-mind.git@e053e330fcfae5580cab304b16649bc54560533d"
.venv/bin/python -m pytest -q
```

这里固定公开 Core 的提交，而非只看版本号。承诺测试会调用真实 Core；仅安装插件自身依赖并不足够。仓库根目录的 `test_reader.py` 会单独验证合成归档的读取和格式化。若只用标准库测试入口，安装 Core 后可分别执行：

```sh
.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
.venv/bin/python test_reader.py
```

无需设置 `CYRENE_DB`。需要初始化插件的承诺测试会临时指定独立插件库，与 Core 测试库分开；构造结束即恢复原环境。不要为跑测试配置生产数据库。

## 旧版旁路验收不在本套件内

承诺测试只复用 `tests/acceptance/stage3_acceptance.py` 的宿主桩和事件夹具。该文件的独立验收入口另需历史旁路模块 `core_shadow` 与配套 wheel，当前公开基线不提供这套组合。上述测试通过不表示旧版旁路验收通过，也不代表已经完成真实 AstrBot 部署验收。
