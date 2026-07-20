import workagent


# 打印当前 workagent 包的版本号
def cmd_version() -> None:
    print(workagent.__version__)
