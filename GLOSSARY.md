# kibitzbot

自托管的 GitHub issue 分诊 bot：对接入项目的新 issue 分类、尝试复现，并跟进后续评论。

## 组件

**Orchestrator**:
kibitzbot 的常驻服务：接收 GitHub 事件、排队、为每次运行准备隔离环境、调用 Harness 并处理其结果。
_Avoid_: 后端、server、daemon

**Harness**:
运行 agent 的外部程序，可以替换；与它所调用的模型不是同一回事。
_Avoid_: agent、CLI、模型

**Verdict**:
Harness 在一个阶段结束时交给 Orchestrator 的结构化结论，是 agent 唯一的对外产出。
_Avoid_: 结果、报告、output

**Soft denial**:
Harness 因拿不到审批而跳过某个工具调用，整次运行却仍报告成功的情况。
_Avoid_: 静默失败、权限错误

**Harness container**:
运行 Harness、持有其模型凭据的容器；issue 相关的命令不在这里执行。
_Avoid_: agent 容器、主容器

**Exec container**:
不含任何凭据、供 agent 通过执行工具运行命令的容器，与 Harness container 共享同一份 worktree。
_Avoid_: 沙箱、runner、worker

## 参与者

**Reporter**:
开这个 issue 的账号。
_Avoid_: 用户、提交者、作者

**Maintainer**:
在目标仓库拥有 collaborator 及以上权限的账号。
_Avoid_: 管理员、owner、成员

## 运行模式

**Shadow mode**:
bot 照常处理事件，但所有 GitHub 写操作只记录、不发布的运行模式。
_Avoid_: dry run、演练模式

**Publish mode**:
bot 处理事件并直接执行全部 GitHub 写操作的运行模式；与 Shadow mode 相对。

**Draft**:
Shadow mode 下被拦截、等待人工评审的一组写操作，连同产生它的 Verdict。
_Avoid_: 预览、草案、pending comment

**Replay**:
在指定的历史代码版本上对已关闭的 issue 重新分诊，以该 issue 的真实结局作为评分标准。
_Avoid_: 回测、benchmark

**Quota reserve**:
Harness 账号的每个额度窗口里留给账号所有者本人使用的部分，按距下次重置的时间等比例缩小；bot 的非必要运行不能占用它。
_Avoid_: 阈值、额度线

## 分诊

**Classification**:
bot 对一个 issue 的判定，从 bug、documentation、enhancement、proposal、question、wontfix、invalid、duplicate 八个主类中取恰好一个；与仓库标签不是一回事。
_Avoid_: 标签、类型、category

**Reproduction**:
在运行环境中执行命令、重现 issue 所述行为的尝试；只有执行记录能证实的结果才算数。
_Avoid_: repro 测试、验证

**Follow-up**:
issue 已分诊后，由新评论触发、续接同一会话的再次处理。
_Avoid_: 跟进、resume、重跑

## 接入项目

**Project profile**:
一个接入项目的设定：工具链、可用的复现平台、Classification 到该仓库已有标签的映射、启用的功能和回复语言。
_Avoid_: 项目配置文件、adapter

**Candidate profile**:
还没部署、只交给 Replay 使用的 Project profile；用它跑出的结果不计入升档门槛。
