# Project profile 放在 kibitzbot 仓库，而不是目标仓库

常见的仓库 bot 从目标仓库读取配置文件，但 kibitzbot 的 Project profile 决定沙箱运行哪个镜像、分配多少资源、bot 可以执行哪些写操作，这些属于运营方的信任边界，不应随目标仓库的提交改变；接入的项目也不一定归运营方所有。因此 profile 与对应的运行镜像定义放在 kibitzbot 仓库的 `profiles/` 下，随版本审查和发布。
