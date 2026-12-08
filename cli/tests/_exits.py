"""用例从使用者所用的入口进入、取回整份出口的共用辅助：各包的测试都用这一份。

点名情形的用例要从使用者所用的入口进入，把出口整份与测试里写出的期望相比（docs/ai-eng/peer-review.md 第一节「代码关口」条）。这里给出
各种入口的取法，使一条用例写成一次整份相等：

- 命令行（部署命令同此）：`cli_exit(argv) == Exit(退出码, 标准输出, 标准错误)`，要给标准输入时 `cli_exit(argv, stdin=字节)`，要一条
  由用例拿着写端、一直开着的标准输入时 `cli_exit(argv, stdin=管道的读端)`（见下「两条流」条）；--json 的标准输出经 `json_doc` 读成值
  再比（见下「比较」条）。本机的发行版本由 `installed_as` 定在包元数据这一层。
- 别的由 `sys.exit(main())` 进入的入口（仓库 `tools/` 下 `main(argv)` 形态的脚本，不带参数、自己读 sys.argv 的 Nova Act worker 入口
  `run_scope.main`）：`main_exit(main, argv) == Exit(退出码, 标准输出, 标准错误)`，同样可给 `stdin`；按 main 的签名调用 `main(argv)` 或
  `main()`，两种入口读到的 `sys.argv` 相同。`cli_exit` 是它在命令行 main 上的特例。
- 被守的行为就是 main 原样抛出异常，或 Ctrl-C 从 main 照常传出（命令行的 main 与别的 main 入口都是）：`raised_exit(main, argv) ==
  CallExit(Raised(异常类型, 整句), 标准输出, 标准错误)`，Ctrl-C 那一种给 `interrupt=True`、结局是 `Raised(KeyboardInterrupt, "")`。
  `sys.argv`、调用方式、`stdin` 与退出码的折算同 `main_exit`，main 没有以异常结束时结局是折成的退出码，与写出的 `Raised` 比对不上。
- Lambda：`lambda_exit(handler, event, None) == LambdaExit(返回值或 Raised, 标准输出各行, 标准错误各行, 日志记录)`。
- 自己往两条流写字的函数（使用者不是命令行，也不是 Lambda 的 handler）：`call_exit(fn, *args) == CallExit(返回值或 Raised, 标准输出,
  标准错误)`；还要核日志的级别、logger 名与带着的异常时 `logged_exit(fn, *args) == LoggedExit(返回值或 Raised, 标准输出, 标准错误,
  [LoggedBy(级别, logger 名, 整句, 异常或 None), …])`。函数的使用者是某条命令（子命令的处理函数、它的渲染与提示、部署 provider 的
  动作）或 handler 时，用例从使用者所用的那个入口进入，不用这两个。
- 公开函数：`outcome(fn, *args) == 返回值`，或 `== Raised(异常类型, 整句)`。辅助取回的 `Raised` 带着抛出的那个异常对象 `error`，相等、
  `typed` 的比较与 `repr` 都不含它：用例要核异常的字段、起因（`__cause__`）或 botocore 的 `response` 时，先整份比 `Raised`，再从
  `error` 取（起因同样整份比：`Raised.of(got.error.__cause__) == Raised(类型, 整句)`）。留着异常对象不延长失败的那几帧的局部变量：取回
  时回溯里已经结束的各帧的局部变量当场释放，失败的函数持有的锁、没有冲出的文件随之放开，与真实进程丢下异常时相同。
- 真实子进程：一次执行到结束的 `process_exit(cmd, stdin=..., env=..., pass_fds=...) == WorkerExit(退出码, 标准输出, 标准错误)`，Nova Act
  的 worker 经它的特例 `novaact_worker_exit(*args, ...)`；被测行为就是流上的字节时（`PYTHONIOENCODING` 一类设置下写出的字节）用参数
  相同的 `process_bytes`，两条流是不解码的 bytes。要与运行中的进程交互的（等一行输出或一个就绪文件、发信号、分次写标准输入）用
  `with running_process(cmd, ...) as proc:`，块里经句柄推进，以 `proc.wait()` 取整份出口，就绪文件用 `wait_for_path(路径)` 等。取法见下
  「真实子进程」一段。Midscene 的 worker 在它自己的测试里取，见 engines/midscene/testing/worker-exit.mts。
- 调用的边界：`aws_requests(monkeypatch)` 记下经 botocore 发出的每一个请求；`file_ops(目录)` 记下那个目录之下的每一次文件操作（打开、
  列举、SQLite 的连接、改名删除建目录这类名字空间的改动）；`spawns()` 记下测试进程起的每一个进程，给出 `refuse` 时拒绝起进程（「这条
  用例不许起子进程」的守卫都用它）。用例把整份序列与写出的期望相比。后两种挂在进程级的审计钩子上：没有审计事件的操作（os.stat 一类）
  与子进程里的操作看不到。`file_ops` 按调用时给出的名字认路径，另有两种落在那个目录之下的操作记录里没有、用例也不失败：经那个目录
  之外、指向它里面的符号链接按名字做的操作，与用观察开始之前取走的 `os.open` 引用做的带 `dir_fd` 的打开。没有摆 moto 的请求不发出，
  由各包共用的测试环境拦下（`_test_environment.real_endpoints_refused`）。
- 目录与文件：`tree(目录) == {".": Dir(), "a.json": File(字节), "link": Link(目标), …}` 是那个目录之下的整份快照，核「没有被碰过」时
  `tree(目录, stat=True)` 另带权限与修改时刻；被测代码写下的文件取字节、按 UTF-8 严格解码再与写出的文字相比，不用会转换换行的读法。
- 人读输出里的表格与树：`parse_output(out) == [行, Table(表头, 各行), Tree(节点), …]`；只比单元格与节点的文字，不比空格数、框线与
  引导线字符（ADR 0047 的测试约定）。`parse_output`、`parse_table` 与 `parse_tree` 缺省要文本恰以一个换行结尾，读渲染函数直接返回、
  末尾不带换行的文字时给 `end=""`（同 `json_doc` 的 `end`），末尾多一个或少一个换行都抛出 ValueError。两种框线都认：写得出圆角框线
  的输出流上的圆角框线与线条字符的引导线，写不出时 textui 改用的 ASCII 字符（ADR 0047「渲染面单点」条）。同一份数据在两种输出流上渲染，格与标签里的文字两种输出流都写得出、标签的续行不以分支开头
  时，解析结果相同：写不出的字符在那个输出流上是转义，解析出的是转义之后的文字；续行以那个输出流的分支开头（前面可以有引导线）时与
  子节点分不开，读成子节点。一张表里两种框线混用时抛出 ValueError；一棵树里另一种写法出现在上一个节点的标签起点之前（引导线
  所在的那几格）时同样抛出，从标签起点开始的文字是那个标签的续行，不论它以什么开头。表格里一格占几行、比同一行别的格矮时，补白的
  一侧随渲染：渲染把表头底端对齐、数据行顶端对齐，表头里一格开头的空片段是补白，数据行里末尾的是补白。补白那一头的一行各格全空时
  （表头的第一行、数据行的最后一条续行）同样抛出 ValueError：分不出是哪一格的文字以换行开头或结尾，读不成确定的值；另一头的一行各格
  全空是各格的内容（见 `parse_table`）。
- 比较：取回的值与期望按确切类型相等，比较函数只有这一份。Python 的值用 `typed(实际) == typed(期望)`：`False` 与 `0`、`2` 与 `2.0`、
  枚举成员与它的字符串值、元组与列表、子类与基类都分得开，字典不比键的先后；浮点数按 repr 比，-0.0 与 0.0 分得开，NaN 与 NaN 相等；
  带时区的 datetime 时间点相同、时区偏移不同时不等。期望一侧经生产数据类自己的构造函数造出时，构造期的改写（`__post_init__`）对两边
  同样生效、比不出来：这时写 `typed(fields_of(实际)) == {字段: 字面量, …}`，`fields_of` 把数据类实例读成字段的字典（只读一层）。
  `parse_table` 解析出的折行的格经 `typed` 时按它自己的规则比（`FoldedCell`）。读 JSON 用 `json_doc`（--json 的整个标准输出，读回被测
  代码写下的 JSON 记录文件时给 `end=""`）与 `json_lines`（逐行写出的 JSON）：文本须恰是标准 JSON 值，首尾与行首行尾多出的空白、重复的
  键、NaN 一类字面量都抛出；读出的对象直接与写出的期望相比（`json_doc(got.out) == {...}`、`json_lines(got.out) == [{...}, …]`），同样
  按确切类型，值内部的空白、键的先后与转义的写法不比；比之前先查整份期望，期望里出现 JSON 没有的类型时比较抛出 TypeError 并指出位置
  （`json_lines` 的期望是各行的值的列表，位置里带项的下标）。
- 按要素比：输出里用例固定不了的部分（真实子进程里的时刻、耗时、随机标识）在期望里写成匹配对象，只有一种：`matching(说明, 判定)`，
  按正则整串匹配字符串的简写 `matching_text(正则)`。`typed`、`json_doc` 与 `json_lines` 的比较在期望里遇到它时把取回的那一处交给
  判定函数，返回真值即相等，判定函数抛出异常算不相等；其余部分照旧按确切类型比。它只写在期望一侧，出现在取回的值里时比较抛出
  TypeError；它的 `repr` 就是给出的说明。不经这三种比较、直接用 `==` 与它相比时抛出 TypeError。
- 带回溯的出口：回溯里各帧的行（文件位置、源码行）随安装位置与解释器版本而变。取回的出口经 `frames_elided` 读一遍，每段回溯的各帧
  换成一行固定的 `"  <各帧>"`、回溯之外原样，再与照这个样子写出的期望整份相等（整份文字与各行的列表都可读，帧的形态不对时抛出
  ValueError）。

命令行、Lambda 与函数的入口在测试进程里执行（`cli_exit`、`main_exit` 与 `raised_exit` 调给出的 `main`，`lambda_exit` 调 handler，
`call_exit` 与 `logged_exit` 调给出的函数），取出口的办法相同，差别只在出口的形态：

- 出口的形态：`cli_exit` 与 `main_exit` 按真实进程 `sys.exit(main(argv))` 的规则把返回值与 SystemExit 折成退出码，两条流是整份文字，
  执行期间 `sys.argv` 是真实进程里的那一份（启动的脚本的绝对路径与 argv，结束时复原）；`raised_exit` 同样设 `sys.argv`、同样折算，
  另把 Exception（给了 `interrupt=True` 时连同 KeyboardInterrupt）记为 `Raised`，出口是 `CallExit`；
  `lambda_exit` 把 Exception 记为 `Raised`，两条流按 \\n 切成行，另记下到达根 logger 的日志记录；`call_exit` 把 Exception 记为
  `Raised`，两条流是整份文字，日志照下面的缺省规则进标准错误、不另记；`logged_exit` 同 `call_exit`，另记下到达根 logger 的日志记录。
  三个函数入口里，只核返回值与两条流的用 `call_exit`，还要核日志记录的用 `logged_exit`，Lambda 的 handler 用 `lambda_exit`。
- 两条流在文件描述符一层取。执行期间描述符 1、2 接到辅助自己的临时文件，0 接空设备，结束后复原。命令一类入口（`cli_exit`、
  `main_exit`、`raised_exit`）给了 `stdin` 时，给的是字节就接上装着这些字节的临时文件（读完即是文件结束）；给的是用例自己打开的、可读
  的文件描述符（int，管道的读端一类）时，执行期间 0 号描述符就是它，用例拿着写端决定什么时候写、什么时候关，执行结束后 0 号描述符
  复原、给出的描述符辅助不关（同一时刻只容一次执行，执行期间要写管道时从另一个线程写，例子见 `cli_exit`）；描述符没有打开、只能写或是
  0、1、2 号时在执行之前抛出 ValueError。`sys.stdin`、`sys.stdout`、`sys.stderr` 换成建在这三个描述符上的文本流，照解释器在标准流是
  管道、编码 UTF-8 时的做法：标准输出写不出的字符即抛出编码错误，标准错误把它写成反斜杠转义、按行冲出。所以经 `print`、`sys.stdout` 与 `sys.stderr`、日志写出的，
  直接写描述符 1、2 的，命令起的子进程继承这两个描述符写出的，都取得到；命令行入口对两条流做的设置（`console.escape_unencodable_output`
  等）作用在这两个流上。执行之后两条流按 UTF-8 严格解码，解码不了即抛出解码错误；它排在下面几种结束方式之后，不盖住它们（见「Ctrl-C」条）。
- 改接的是整个进程的描述符与标准流：执行期间别的线程（用例自己的线程、命令起的线程）经这些途径写出的，同样算进这一次。各次执行按进入时
  保存的那一份复原，两次在时间上交叠时复原的先后对不上，进程的描述符、标准流与钩子会停在错的状态，所以同一时刻只容一次执行：已有一次
  没有结束（在另一个线程里，或在同一个线程里嵌套进入）时进入即抛出 RuntimeError，不动任何状态。单独使用的
  `logging_without_test_handlers` 同样改整个进程的日志处理器：另一个线程里有一次执行或一段这样的块没有结束时，进入它同样抛出；同一个
  线程里它可以嵌在执行之中、执行也可以嵌在它之中（后进先出，复原的先后对得上）。
- 日志：执行期间摘掉测试框架挂在各 logger 上的处理器，结束后挂回，于是真实进程的缺省规则照常生效：沿 logger 链找不到处理器的 WARNING
  及以上的记录由 `logging.lastResort` 写到标准错误（只写消息），调用过 `logging.basicConfig` 之后按它的格式写。根 logger 的处理器与
  级别在结束时复原（`basicConfig` 加上的处理器绑着这次执行的标准错误）。`lambda_exit` 另在根 logger 上挂一个不设级别的记录器，记下到达
  根的每一条：Lambda 的运行时在根上挂的处理器不设级别。所以在 `lambda_exit` 里落到 `lastResort` 的只有不向上传播、自己又没有处理器的
  logger 的记录，`basicConfig` 见根上已有处理器、什么也不加。`logged_exit` 记下的是同一组记录，却不挂处理器（执行期间换上
  `logging.Logger.callHandlers`，交给各处理器之前记下），日志照 `call_exit` 的缺省规则写出，同一条记录可能既在标准错误上、又在记录里；
  整句取不出的记录不记下，照样交给处理器，由它照真实进程的做法报出（见 `logged_exit`）。
- 三条途径另核：警告（执行期间装上真实进程的缺省过滤器，被它过滤掉的不算）、线程里没有处理的异常、无处可抛的异常。真实进程把这三种写
  到标准错误上，测试进程里它们被测试框架收走，辅助不把它们写进 `err`；执行期间出现任何一条，入口返回之后辅助以 `pytest.fail` 让用例
  失败，说明逐条列出种类、内容与出处，入口随后抛出了异常时末尾写出它（见「Ctrl-C」条）。生产代码不经这三条途径输出（ADR 0041 决策三「往终端写字的办法是一张名单」，护栏是
  `test_output_channels.py`）。
- Ctrl-C（KeyboardInterrupt）从入口抛出时同样 `pytest.fail`，不中止整个测试会话（`raised_exit` 给了 `interrupt=True` 时除外，它把
  Ctrl-C 记进出口）；别的异常照常抛出（`raised_exit`、`call_exit`、`logged_exit` 与 `lambda_exit` 把 Exception 记为 `Raised`，别的
  BaseException 照常抛出）。没有返回出口时（三条途径上有输出、Ctrl-C、照常抛出的异常、取回的流解不了码），至此取到的两条流写回测试
  进程的标准输出与标准错误，用例失败时测试框架显示它们；被守的行为就是入口原样抛出异常或 Ctrl-C 照常传出的用例用 `raised_exit`，
  不从 capsys 读。解不了码的那一条写回的是一行说明，写明它不是 UTF-8、有多少字节，Ctrl-C 那一句说明里同样这样写它。几种同时出现时
  按三条途径、Ctrl-C、照常抛出的异常、解码错误的先后结束；排在前面的那一种报出时，后面几种的事实仍看得到：三条途径的说明末尾写出入口
  随后抛出的异常，解不了码的流写回的是那一行说明。记进 `Raised` 的异常不在这几种之中，它的事实同样留在报出的失败里：三条途径的说明
  末尾照样写出「入口随后抛出」它；出口因为流解不了码交不出来时，抛出的解码错误以它为起因（`__cause__` 就是那个异常），用例从那里取。
- 执行到某一步时已经写出了什么：布置的替身里调用 `written_so_far()`，读而不取走。它先冲出标准输出的缓冲再读，所以调用过它的那一次
  执行里，标准输出上 Python 写出的与子进程继承描述符写出的先后不再与真实进程相同：要核这个先后的用例不调用它。
- 标准流之上的替身：执行之前或执行期间有替身装在某个标准流之上（`StreamLayer`，如 `_inline_children` 按线程分流的流）时，辅助不换掉
  它，只换它最底下那一层的去向，结束时那一层的去向改回执行之前的流、替身留着。

取不到的：入口返回之后才写出的（仍在执行的线程与子进程、atexit 登记的函数、解释器退出时的收尾），入口返回之后的垃圾回收里无处可抛的
异常，以及名单之外的两种：模块导入时取走留用的标准流写出的，经 `sys.__stdout__`、`sys.__stderr__` 写出而到入口返回之后才冲出的。
`logged_exit` 的记录另取不到两种：logger 的子类改写了 `callHandlers`、不经 `logging.Logger` 的那一个交出记录时，它的记录不进 `logged`；
整句取不出的记录不进 `logged`（处理器照常报出它）。
不在保证之内的：辅助按仓库的 pytest 配置执行，带改根 logger 级别的选项（`--log-level`、`log_level`）执行测试时，执行期间根 logger 的
级别不是真实进程的缺省。标准输出的缓冲大小与真实进程不同：辅助的缓冲是 `io.DEFAULT_BUFFER_SIZE`（3.13 上 8192 字节），真实进程按管道
的块大小，所以 Python 经标准输出累计写出超过辅助的缓冲、又有子进程继承描述符写标准输出时，两者在出口里的先后不在保证之内。同一条用例
里先后几次执行之间延续的状态，辅助不清理：辅助只复原根 logger 的处理器与级别，别的 logger 上留下的处理器、级别与 `propagate`
延续到这条用例里的下一次执行（各包共用的测试环境在每条用例结束之后把各 logger 复原，见 `_test_environment.py`）；生产代码模块级的缓存同样不由辅助清理，由各包共用的测试环境逐条用例清（`compose._CAPABILITIES_CACHE`、
`compose._nova_act_timeout_cached` 与 `subprocess_engine._scope_colors`，见 `_test_environment.py` 的 `module_caches_cleared`）。
不仿真的：入口之外的那一段进程，即入口脚本、未捕获异常的回溯与退出码（这里以异常抛给用例），以及真实进程把退出码截成低 8 位（这里原样
给出 SystemExit 带的整数）；`lambda_exit` 与 `logged_exit` 记下带异常的日志记录时就释放那个异常回溯里已经结束的各帧的局部变量，真实
进程里它们留到处理那个异常的 except 块结束：在同一个 except 块里、记下日志之后，那几帧持有的锁与没有冲出的文件这里已经放开，真实进程
里还没有。

真实子进程：`process_exit`、`process_bytes`、`novaact_worker_exit` 与 `running_process` 起的是真实的进程，取法与上面几种不同。

- 起进程：env 不给时用 `worker_env()`。标准输入不给时接空设备，给出 bytes 或 str（按 UTF-8 编码）时一次写完再关；`running_process` 另可
  给 `KEEP_OPEN`，写端留在句柄上，由用例经 `write` 分次写、`close_stdin` 关闭，关闭之前子进程读不到文件结束。`pass_fds` 里的描述符交给
  子进程、在子进程里同号可用（回报管道、事件管道的写端），辅助不替用例关它们。子进程以缺省的信号处置与空的信号屏蔽字起：测试进程在
  非交互 shell 的后台执行时带着的「忽略 SIGINT、SIGQUIT」、经 nohup 执行时带着的「忽略 SIGHUP」都不传给它；要它以忽略或屏蔽某些信号
  起时给 `running_process` 的 `ignored`、`blocked`，要它在新的会话里起时给 `start_new_session=True`。子进程只继承描述符 0、1、2 与
  `pass_fds` 列出的，几个 `running_process` 的块可以同时开着，各自的管道互不相通。
- 两条流：辅助在后台一直读两条管道到文件结束（子进程写多少都不会堵在管道上）。出口是退出码（被信号结束时是负的信号号）与两条流的全文，
  按 UTF-8 严格解码，不是 UTF-8 时抛出 UnicodeDecodeError；`process_bytes` 与 `running_process(..., raw=True)` 不解码。子进程自己再起的
  后代进程经继承的管道写出的同样计入。直接子进程结束之后还要等两条流关闭：2 秒之内没有都关闭（后代进程仍持有输出管道）时不再读，以写明
  这一点的一句让用例失败，后代进程留给用例自己结束（与 Midscene 一侧的 `processExit` 相同）。取不到的：入口交回出口之后才写出的（那时
  两条流已经关闭），与子进程把两条流改接到别处之后写的。
- 句柄：`pid`；`running`（直接子进程还没有结束，停住的也算）；`send(信号)`；`write` 与 `close_stdin`（只用在 `KEEP_OPEN` 上）；
  `wait_line(流, 期望)` 等那条流上出现与期望相等的一行，交回那一行：一行连同换行符，流结束时末尾没有换行的那一段也是一行，期望是整行的
  文字（raw 时是字节）或匹配对象、按 `typed` 那一层比，为 None 时交回下一行，从上一次在这条流上交回的那一行之后往下看，等到的行仍在最后
  的整份出口里；`wait_closed()` 等两条流都读到文件结束（子进程这时可以还在）；`wait()` 等直接子进程结束、两条流读完，交回整份出口，块结
  束之后同样可用。三种等待都可给 timeout，不给时（或给出的比块剩下的时限长时）等到块的时限。就绪文件用模块层的 `wait_for_path` 等，它只
  看路径、不看子进程：子进程在写下文件之前就结束时要等满它的时限才失败。
- 时限与失败：`timeout` 是整个块的时限（一次执行到结束的入口是这一次执行的），从起进程算起，几个入口缺省都是 120 秒。到时辅助向子进程发
  SIGTERM，5 秒之后仍在再发 SIGKILL，用例这时等在自己与子进程之间的管道上的读、阻塞在 `write` 上的写也随之结束；随后 `running_process`
  的句柄让用例失败，说明写出发过的信号与退出码，一次执行到结束的入口照 subprocess.run 抛出 subprocess.TimeoutExpired。`wait` 等到它自己
  的 timeout 时同样先结束子进程再让用例失败；`wait_line` 与 `wait_closed` 等不到、或等的那条流先结束了时让用例失败，说明写出等到的是这
  次给出的 timeout 还是块的时限，直接子进程已结束时写出它的退出码，后代进程仍持有输出管道时写明这一点，子进程随块的结束而结束。块正常结
  束时子进程须已结束：还在的由辅助照上面的办法结束，再让用例失败；块里抛出异常时同样结束子进程，异常照原样抛出。辅助让用例失败的说明末
  尾写出至此取到的两条流；没有交回出口时（块里抛出异常、辅助让用例失败、一次执行到结束的入口抛出），至此取到的两条流写回测试进程的标准
  输出与标准错误，规则同上「Ctrl-C」条。

别的包的测试经 `sys.path` 导入这个文件（与 `_doc_rules.py` 的复用方式相同），例如 deploy_aws/tests 下：

    REPO = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(REPO / "cli" / "tests"))
    from _exits import cli_exit, Exit  # noqa: E402

模块顶层只依赖标准库：各个包的依赖在用到它的函数里导入，core 与 runtime 的测试导入这个文件时不会连带导入 CLI。
"""
from __future__ import annotations

import collections.abc
import contextlib
import dataclasses
import datetime
import errno
import inspect
import io
import json
import logging
import math
import os
import re
import selectors
import signal
import stat as stat_module
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import warnings
from dataclasses import dataclass
from typing import Any, Callable, Mapping, NamedTuple, Sequence
from urllib.parse import unquote, urlsplit

__all__ = [
    "Exit", "cli_exit", "main_exit", "raised_exit", "installed_as", "Raised", "outcome", "CallExit", "call_exit", "LoggedBy",
    "LoggedExit", "logged_exit", "Logged", "LambdaExit", "lambda_exit",
    "StreamLayer", "written_so_far", "logging_without_test_handlers", "WorkerExit", "worker_env", "process_exit", "novaact_worker_exit",
    "process_bytes", "KEEP_OPEN", "RunningProcess", "running_process", "wait_for_path",
    "typed", "fields_of", "json_lines", "json_doc", "frames_elided", "matching", "matching_text",
    "AwsRequest", "aws_requests", "FileOp", "DescriptorRelativeOperation", "file_ops", "Spawn", "SpawnRefused", "spawns", "File",
    "Dir", "Link", "Other", "tree", "Table", "Tree", "FoldedCell", "parse_table", "parse_tree",
    "parse_output",
]


# ── 各执行入口的执行环境 ──────────────────────────────────────────────────────

class StreamLayer:
    """装在某个标准流之上的一层替身：自己处理一部分写入，其余转交给底下的流 `base`（`_inline_children` 按线程分流的流即是）。
    各执行入口（`cli_exit`、`main_exit`、`raised_exit`、`call_exit`、`logged_exit`、`lambda_exit`）执行期间不换掉这一层，只把这条链最
    底下那一层的 `base` 换成辅助自己的流，结束时改回执行之前的流。"""

    base: Any


class _Slot:
    """一个标准流（`sys.stdin`、`sys.stdout`、`sys.stderr` 之一）在执行期间改接到 `ours`，`restore` 复原。"""

    def __init__(self, name: str, ours: io.TextIOWrapper) -> None:
        self.name, self.ours = name, ours
        current = getattr(sys, name)
        bottom = None
        while isinstance(current, StreamLayer):
            bottom, current = current, current.base
        self.before = current
        if bottom is None:
            setattr(sys, name, ours)
        else:
            bottom.base = ours

    def restore(self) -> None:
        current = getattr(sys, self.name)
        while isinstance(current, StreamLayer) and current.base is not self.ours:
            current = current.base
        if isinstance(current, StreamLayer):   # 执行之前或执行期间装上的替身：它的去向改回执行之前的流，替身留着
            current.base = self.before
        else:
            setattr(sys, self.name, self.before)


def _process_streams() -> tuple[io.TextIOWrapper, io.TextIOWrapper, io.TextIOWrapper]:
    """照解释器在标准流是管道、编码 UTF-8 时的做法在描述符 0、1、2 上建三个文本流：标准输出写不出的字符抛出编码错误、写满缓冲才冲出；
    标准错误写成反斜杠转义、按行冲出；换行符原样写出。描述符归辅助管，关闭流时不关描述符。"""
    streams = []
    for fd, name, errors in ((0, "<stdin>", "strict"), (1, "<stdout>", "strict"), (2, "<stderr>", "backslashreplace")):
        raw = io.FileIO(fd, "r" if fd == 0 else "w", closefd=False)
        raw.name = name
        buffered = io.BufferedReader(raw) if fd == 0 else io.BufferedWriter(raw)
        streams.append(io.TextIOWrapper(buffered, encoding="utf-8", errors=errors, newline="\n", line_buffering=fd == 2))
    return streams[0], streams[1], streams[2]


# 捕获用的临时文件放在模块导入时的系统临时目录里：用例把 `tempfile.tempdir` 换成自己的目录时，这些文件不落进它观察的目录
_CAPTURE_DIR = tempfile.gettempdir()


class _Holder(NamedTuple):
    """正在改测试进程状态的一段：所在的线程（标识与名字）、哪个辅助；是一次执行时带着它的 `_Stdio`，单独使用的
    `logging_without_test_handlers` 为 None。"""
    thread: int
    thread_name: str
    helper: str
    stdio: "_Stdio | None"


_HOLDERS: list[_Holder] = []   # 正在改测试进程状态的各段，按进入的先后；其中的执行至多一次（`written_so_far` 读它）
_HOLDERS_LOCK = threading.Lock()


def _hold(helper: str, stdio: "_Stdio | None") -> _Holder:
    """登记一段改测试进程状态的块（规则见模块头）：另一个线程里有一段没有结束，或要登记的是一次执行而同一个线程里已有一次执行没有结束，
    即抛出 RuntimeError，不登记、不动任何状态。"""
    me = threading.current_thread()
    with _HOLDERS_LOCK:
        for other in _HOLDERS:
            if other.thread != me.ident:
                raise RuntimeError(
                    f"{helper} 改的是整个测试进程的状态：线程 {other.thread_name} 里的 {other.helper} 还没有结束，线程 {me.name} "
                    "不能同时进入。改测试进程状态的各段在时间上不能交叠。")
            if stdio is not None and other.stdio is not None:
                raise RuntimeError(
                    f"{helper} 改的是整个测试进程的状态：这个线程（{me.name}）里的一次 {other.helper} 还没有结束，它之中不能再开始一次"
                    "执行。")
        holder = _Holder(me.ident, me.name, helper, stdio)
        _HOLDERS.append(holder)
    return holder


def _unhold(holder: _Holder) -> None:
    with _HOLDERS_LOCK:
        _HOLDERS.remove(holder)


class _Captured(NamedTuple):
    """一次执行结束时取到的一条流：哪一条（标准输出或标准错误）与它的全部字节。按 UTF-8 严格解码，不做替换。"""
    stream: str
    data: bytes

    def text(self) -> str:
        """全文；含不是 UTF-8 的字节时抛出 UnicodeDecodeError。"""
        return self.data.decode("utf-8")

    def decodable(self) -> bool:
        try:
            self.text()
        except UnicodeDecodeError:
            return False
        return True

    def shown(self) -> str:
        """说明里怎样写它（接在流的名字之后）：解得了码时是全文的 repr，解不了时写明它不是 UTF-8、有多少字节。"""
        return f"是 {self.text()!r}" if self.decodable() else f"不是 UTF-8 的文字（共 {len(self.data)} 个字节）"

    def written_back(self, helper: str) -> str:
        """不返回出口时写回测试进程的文字：解得了码时是全文，解不了时是写明这一点的一行（字节写回测试框架的捕获会使它读不出）。"""
        if self.decodable():
            return self.text()
        return f"（{helper} 取到的{self.stream}不是 UTF-8 的文字，共 {len(self.data)} 个字节）\n"


class _Stdio:
    """执行期间的三个描述符与三个标准流（见模块头）。退出之后 `captured` 是两条流的全部字节（标准输出、标准错误），解码留给
    `_exit_streams`：解码错误排在别的几种失败之后（见模块头「Ctrl-C」条）。

    改接的是整个进程的状态，按「进入时保存的那一份」复原：进入时先经 `_hold` 登记，与别的段交叠时即抛出 RuntimeError，不动任何状态；
    复原之后才撤下登记。`stdin` 是 `_stdin_given` 核过的标准输入：None、字节，或用例打开的可读的描述符（辅助只把它接到 0 上，不关它）。"""

    def __init__(self, helper: str, stdin: bytes | int | None) -> None:
        self._helper, self._stdin = helper, stdin
        self.captured: tuple[_Captured, _Captured] = (_Captured("标准输出", b""), _Captured("标准错误", b""))

    def __enter__(self) -> "_Stdio":
        self._holder = _hold(self._helper, self)
        try:
            self._enter()
        except BaseException:
            _unhold(self._holder)
            raise
        return self

    def _enter(self) -> None:
        given_fd = isinstance(self._stdin, int)
        _IN_HOOK.active = True   # 辅助自己的打开不进文件操作的记录（`file_ops`）
        try:
            stdin_file = None if given_fd else open(os.devnull, "rb") if self._stdin is None else \
                tempfile.TemporaryFile(dir=_CAPTURE_DIR)
            self._files = [stdin_file, tempfile.TemporaryFile(dir=_CAPTURE_DIR), tempfile.TemporaryFile(dir=_CAPTURE_DIR)]
        finally:
            _IN_HOOK.active = False
        if isinstance(self._stdin, bytes):
            self._files[0].write(self._stdin)
            self._files[0].seek(0)
        for stream in (sys.stdout, sys.stderr):   # 执行之前缓冲着的输出写到原来的去向
            with contextlib.suppress(Exception):
                stream.flush()
        self._saved = [os.dup(fd) for fd in (0, 1, 2)]
        try:
            for fd, f in zip((0, 1, 2), self._files):
                os.dup2(self._stdin if f is None else f.fileno(), fd)
            self.stdin, self.stdout, self.stderr = streams = _process_streams()
        except BaseException:
            self._restore_descriptors()
            raise
        self._slots = [_Slot(name, stream) for name, stream in zip(("stdin", "stdout", "stderr"), streams)]

    def _restore_descriptors(self) -> None:
        for fd, saved in zip((0, 1, 2), self._saved):
            os.dup2(saved, fd)
            os.close(saved)
        for f in self._files:
            if f is not None:   # 用例给出的描述符归用例管，不关
                f.close()

    def written(self) -> tuple[str, str]:
        """至此写出的两条流的全文（按 UTF-8 严格解码）：先冲出两个标准流，读而不取走。"""
        for stream in (self.stdout, self.stderr):
            stream.flush()
        return tuple(os.pread(f.fileno(), os.fstat(f.fileno()).st_size, 0).decode("utf-8") for f in self._files[1:])

    def __exit__(self, *exc_info: Any) -> None:
        try:
            for stream in (self.stdout, self.stderr):
                with contextlib.suppress(Exception):
                    stream.flush()
            for slot in reversed(self._slots):
                slot.restore()
            for stream in (self.stdin, self.stdout, self.stderr):   # 还拿着它们的线程此后写入即报错，不写进复原之后的描述符
                with contextlib.suppress(Exception):
                    stream.close()
            captured = []
            for f in self._files[1:]:
                f.seek(0)
                captured.append(f.read())
        finally:
            try:
                self._restore_descriptors()
            finally:
                _unhold(self._holder)   # 复原之后才让下一段进入
        self.captured = (_Captured("标准输出", captured[0]), _Captured("标准错误", captured[1]))


def _stdin_given(helper: str, stdin: object) -> bytes | int | None:
    """命令一类入口（`cli_exit`、`main_exit`、`raised_exit`）收到的 `stdin` 合不合用，在动任何状态之前核：None、字节，或用例自己打开的、
    可读的文件描述符（int，管道的读端一类）。描述符没有打开（负数与超出描述符范围的数同此）、只能写，或是测试进程自己的 0、1、2 号描述符
    （执行期间它们被换掉）时抛出 ValueError；别的类型（含 bool、str）抛出 TypeError。"""
    if stdin is None or isinstance(stdin, bytes):
        return stdin
    if type(stdin) is not int:
        raise TypeError(f"{helper} 的 stdin 须是字节，或用例自己打开的可读的文件描述符（int），给出的是 {stdin!r}")
    import fcntl

    if stdin in (0, 1, 2):
        raise ValueError(f"{helper} 的 stdin 给的是测试进程自己的 {stdin} 号描述符：执行期间 0、1、2 号描述符都被换掉，给一个用例自己"
                         "打开的描述符（如 os.pipe() 的读端）")
    try:
        flags = fcntl.fcntl(stdin, fcntl.F_GETFL)
    except (OSError, ValueError, OverflowError):   # 没有打开的是 OSError，负数是 ValueError，超出 C int 的是 OverflowError
        raise ValueError(f"{helper} 的 stdin 给的描述符 {stdin} 没有打开") from None
    if flags & os.O_ACCMODE == os.O_WRONLY:
        raise ValueError(f"{helper} 的 stdin 给的描述符 {stdin} 只能写、不能读（给的是不是管道的写端？）")
    return stdin


def written_so_far() -> tuple[str, str]:
    """一次执行（`cli_exit`、`main_exit`、`raised_exit`、`call_exit`、`logged_exit` 或 `lambda_exit`）期间调用：两条流至此写出的全文
    (标准输出, 标准错误)，读而不取走，执行结束时的出口里照样有它们；与出口一样按 UTF-8 严格解码，解码不了即抛出。用例要核对命令执行
    到某一步时已经写出了什么，在布置的替身里调用它。不在执行期间调用（只在单独使用的 `logging_without_test_handlers` 块里也算不在）即
    抛出 RuntimeError。

    读之前先冲出标准输出的缓冲：调用过它的那一次执行里，标准输出上 Python 写出的与子进程继承描述符写出的先后不再与真实进程相同（真实
    进程里缓冲写满或结束时才冲出），要核这个先后的用例不调用它。

    例：替身里 `calls.append(("schedule", *written_so_far()))`，之后 `assert calls == [("schedule", "", "plan: 1 job(s) …\n")]`
    """
    with _HOLDERS_LOCK:
        stdio = next((holder.stdio for holder in _HOLDERS if holder.stdio is not None), None)
    if stdio is None:
        raise RuntimeError("written_so_far 只在 cli_exit、main_exit、raised_exit、call_exit、logged_exit 或 lambda_exit 执行期间可用")
    return stdio.written()


def _is_test_log_handler(handler: logging.Handler) -> bool:
    """测试框架自己挂上的日志处理器（它在每一段开始时挂上、结束时摘下）。这一条判定只有这一份：执行期间摘下的、各包共用的测试环境在用例
    之间复原时略过的，都按它认。"""
    return type(handler).__module__ == "_pytest.logging"


def _loggers() -> list[logging.Logger]:
    """测试进程里此刻的全部 logger：根 logger，与按名字建过的每一个（占位的 PlaceHolder 不算）。"""
    return [logging.getLogger(), *(lg for lg in list(logging.Logger.manager.loggerDict.values()) if isinstance(lg, logging.Logger))]


@contextlib.contextmanager
def logging_without_test_handlers():
    """在 with 块里摘掉测试框架挂在各 logger 上的处理器，结束后挂回；根 logger 的处理器与级别在结束时复原。块里的日志照真实进程的缺省
    规则写出（见模块头）。各执行入口（`cli_exit`、`main_exit`、`raised_exit`、`call_exit`、`logged_exit`、`lambda_exit`）在执行期间用它；
    入口返回之后仍在执行的后台
    进程替身（`_inline_children`）要照真实进程写日志时，用例在等它的那一段用它。改的是整个进程的日志处理器：另一个线程里有一次执行或
    一段这样的块没有结束时进入即抛出 RuntimeError，不动任何状态（见模块头）。

    例：`with logging_without_test_handlers(): inline_children.settle()`
    """
    holder = _hold("logging_without_test_handlers", None)
    try:
        root = logging.getLogger()
        root_handlers, root_level = list(root.handlers), root.level
        removed: list[tuple[logging.Logger, logging.Handler]] = []
        for logger in _loggers():
            for handler in list(logger.handlers):
                if _is_test_log_handler(handler):
                    logger.removeHandler(handler)
                    removed.append((logger, handler))
        try:
            yield
        finally:
            for handler in list(root.handlers):
                root.removeHandler(handler)
            for handler in root_handlers:
                root.addHandler(handler)
            root.setLevel(root_level)
            for logger, handler in removed:
                if logger is not root:
                    logger.addHandler(handler)
    finally:
        _unhold(holder)


# 真实进程（不带 -W、PYTHONWARNINGS 与 -X dev）的缺省警告过滤器；test_exits.py 与真实子进程的 `warnings.filters` 核对
_PROCESS_WARNING_FILTERS = [
    ("default", None, DeprecationWarning, "__main__", 0),
    ("ignore", None, DeprecationWarning, None, 0),
    ("ignore", None, PendingDeprecationWarning, None, 0),
    ("ignore", None, ImportWarning, None, 0),
    ("ignore", None, ResourceWarning, None, 0),
]


def _where(tb: Any) -> str:
    """回溯最里面那一帧的文件与行号；没有回溯时说没有。"""
    if tb is None:
        return "没有回溯"
    while tb.tb_next is not None:
        tb = tb.tb_next
    return f"{tb.tb_frame.f_code.co_filename}:{tb.tb_lineno}"


def _described(exc_type: Any, exc: BaseException | None) -> str:
    """说明里怎样写一个异常：「类型名: 整句」；没有异常对象或整句为空（`KeyboardInterrupt()` 一类）时只写类型名。"""
    name = str(getattr(exc_type, "__name__", exc_type))
    message = "" if exc is None else str(exc)
    return f"{name}: {message}" if message else name


class _Routes:
    """执行期间另核的三条途径（见模块头）：`found` 按出现的先后记下真实进程会显示的每一条，记的是写成的说明，不留异常对象。"""

    def __init__(self) -> None:
        self.found: list[str] = []

    def __enter__(self) -> "_Routes":
        self._warnings = warnings.catch_warnings()
        self._warnings.__enter__()
        warnings.resetwarnings()
        warnings.filters.extend(_PROCESS_WARNING_FILTERS)
        warnings.showwarning = self._warning
        self._hooks = (threading.excepthook, sys.unraisablehook)
        threading.excepthook, sys.unraisablehook = self._thread_exception, self._unraisable
        return self

    def __exit__(self, *exc_info: Any) -> None:
        threading.excepthook, sys.unraisablehook = self._hooks
        self._warnings.__exit__(None, None, None)

    def _warning(self, message, category, filename, lineno, file=None, line=None) -> None:
        self.found.append(f"警告 {category.__name__}: {message}（出处 {filename}:{lineno}）")

    def _thread_exception(self, args: Any) -> None:
        if args.exc_type is SystemExit:   # 解释器缺省的钩子对它不显示
            return
        name = args.thread.name if args.thread is not None else "（已不在）"
        self.found.append(f"线程 {name} 里没有处理的异常 {_described(args.exc_type, args.exc_value)}"
                          f"（出处 {_where(args.exc_traceback)}）")

    def _unraisable(self, unraisable: Any) -> None:
        head = unraisable.err_msg or "Exception ignored in"
        if unraisable.object is not None:
            head = f"{head}: {unraisable.object!r}"
        self.found.append(f"无处可抛的异常 {_described(unraisable.exc_type, unraisable.exc_value)}（{head}；出处 "
                          f"{_where(unraisable.exc_traceback)}）")

    def fail_if_any(self, helper: str, then: BaseException | None) -> None:
        """三条途径上有输出时让用例失败。`then` 是入口随后抛出的异常（照常抛出的，或记进出口的），说明的末尾写出它。"""
        if not self.found:
            return
        import pytest

        after = "" if then is None else f"\n入口随后抛出 {_described(type(then), then)}。"
        pytest.fail(f"{helper} 执行期间，入口经警告、线程里没有处理的异常或无处可抛的异常写出了 {len(self.found)} 条输出；真实进程把"
                    "它们写到标准错误上，这里不计入标准错误，用例因此失败：\n"
                    + "\n".join(f"- {item}" for item in self.found) + after)


def _exit_streams(helper: str, raised: BaseException | None, recorded: BaseException | None, routes: _Routes,
                  stdio: _Stdio) -> tuple[str, str]:
    """一次执行结束之后的两条流：入口正常结束、三条途径上没有输出、两条流都是 UTF-8 时返回 (标准输出全文, 标准错误全文)。`raised` 是
    入口照常抛出的异常，`recorded` 是记进出口的异常（见 `_execute` 的 `records`），没有时都是 None。

    否则不返回出口：至此取到的两条流写回测试进程，再让用例失败或抛出。写回什么、几种失败的先后，与 `recorded` 怎样作为解码错误的起因，
    见模块头「Ctrl-C」条。"""
    out, err = stdio.captured
    if raised is None and not routes.found and out.decodable() and err.decodable():
        return out.text(), err.text()
    sys.stdout.write(out.written_back(helper))
    sys.stderr.write(err.written_back(helper))
    routes.fail_if_any(helper, raised if raised is not None else recorded)
    if isinstance(raised, KeyboardInterrupt):
        import pytest

        pytest.fail(f"{helper} 执行的入口没有在自己之内处理 Ctrl-C：KeyboardInterrupt 从入口抛出（真实进程这时打出回溯、以 SIGINT 结束）。"
                    f"至此的标准输出{out.shown()}，标准错误{err.shown()}")
    if raised is not None:
        raise raised
    try:
        return out.text(), err.text()   # 有一条解不了码：先解的标准输出、再标准错误
    except UnicodeDecodeError as exc:
        if recorded is None:
            raise
        raise exc from recorded


class _RootReached:
    """执行期间记下到达根 logger 的每一条记录（`logged_exit` 用），不改变记录怎样写出：不往 logger 上挂处理器（挂上一个，没有处理器时由
    `logging.lastResort` 写到标准错误的那一条规则就不再生效），而是在执行期间换上 `logging.Logger.callHandlers`，它沿 logger 链交给各
    处理器之前，记下链能走到根（一路上的 logger 都向上传播）的那一条，再照原来的做法交出去。哪些记录到得了根，与根上挂一个不设级别的
    处理器时它收到的相同（`lambda_exit` 记的就是那一种）。日志行里的时刻与回溯的文件位置每次不同，这里按要素记下；整句取不出的记录
    （见 `logged_exit`）不记下，照样交出去。"""

    def __init__(self) -> None:
        self.records: list[LoggedBy] = []

    def __enter__(self) -> "_RootReached":
        self._real = real = logging.Logger.callHandlers
        records, root = self.records, logging.getLogger()

        def call_handlers(logger: logging.Logger, record: logging.LogRecord) -> None:
            chain: logging.Logger | None = logger
            while chain is not None and chain is not root and chain.propagate:
                chain = chain.parent
            if chain is root:
                try:
                    message = record.getMessage()
                    error = record.exc_info[1] if record.exc_info else None
                    exc = None if error is None else Raised.of(error)
                except Exception:  # noqa: BLE001 —— 整句取不出的记录不记下，照常交给处理器，由它照真实进程的做法报出
                    pass
                else:
                    records.append(LoggedBy(record.levelname, record.name, message, exc))
            real(logger, record)

        logging.Logger.callHandlers = call_handlers   # type: ignore[method-assign]
        return self

    def __exit__(self, *exc_info: Any) -> None:
        logging.Logger.callHandlers = self._real   # type: ignore[method-assign]


def _execute(helper: str, stdin: bytes | int | None, entry: Callable[[], Any], *, log: logging.Handler | None = None,
             observe: _RootReached | None = None, finish: Callable[[Any, io.TextIOWrapper], Any] | None = None,
             records: tuple[type[BaseException], ...] = ()) -> tuple[Any, str, str]:
    """各执行入口共用的一次执行（取法与规则见模块头）：在辅助的描述符与标准流上、摘掉测试框架的日志处理器、另核三条途径，调用一次
    `entry()`。`log` 给出时执行期间挂在根 logger 上，`observe` 给出时执行期间记下到达根 logger 的记录。`entry` 抛出的异常是 `records`
    里某一类的（函数一类入口与 `raised_exit` 是 Exception，`raised_exit` 给了 `interrupt=True` 时连同 KeyboardInterrupt）记进出口，
    返回值是它的 `Raised`；别的异常照常交给 `_exit_streams`。`entry` 正常返回时，`finish(返回值, 辅助的标准错误)` 在两条流复原之前
    执行（命令行一类入口在这里把文字形态的退出值写到标准错误），返回值换成它的结果。返回 (返回值, 标准输出全文, 标准错误全文)；没有
    返回出口时按 `_exit_streams` 让用例失败或抛出。"""
    raised: BaseException | None = None
    recorded: BaseException | None = None
    returned: Any = None
    with _Stdio(helper, stdin) as stdio:
        with logging_without_test_handlers(), _Routes() as routes, observe or contextlib.nullcontext():
            if log is not None:
                logging.getLogger().addHandler(log)
            try:
                returned = entry()
            except BaseException as exc:  # noqa: BLE001 —— 复原之后再交给 `_exit_streams` 分流
                if isinstance(exc, records):   # 在执行期间取 `Raised`：释放各帧引起的终结器也在执行期间执行（见 `Raised.of`）
                    returned, recorded = Raised.of(exc), exc
                else:
                    raised = exc
        if raised is None and recorded is None and finish is not None:
            returned = finish(returned, stdio.stderr)
    out, err = _exit_streams(helper, raised, recorded, routes, stdio)
    return returned, out, err


# ── 命令行与别的 main(argv) 入口 ──────────────────────────────────────────────

class Exit(NamedTuple):
    """命令行的整份出口：退出码、整个标准输出、整个标准错误。"""
    code: int
    out: str
    err: str


def _exit_status(value: object) -> tuple[int, str]:
    """`sys.exit(value)` 在真实进程里的结果：(退出码, 另写到标准错误的文字)。None 是 0，整数原样，其余写出它的文字、以 1 退出。"""
    if value is None:
        return 0, ""
    if isinstance(value, int):
        return int(value), ""
    return 1, f"{value}\n"


def _takes_argv(main: Callable[..., Any]) -> bool:
    """main 收不收 argv：签名里有位置参数（含 `*args`）即收，没有（不带参数、只有仅限关键字的参数或 `**kwargs`）即不收；取不到签名时
    按收处理。"""
    try:
        parameters = inspect.signature(main).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL) for p in parameters)


def _main_exit(helper: str, main: Callable[..., Any], argv: Sequence[str], stdin: bytes | int | None, script: str, *,
               records: tuple[type[BaseException], ...] = ()) -> tuple[Any, str, str]:
    """`cli_exit`、`main_exit` 与 `raised_exit` 的那一次执行：`sys.argv` 设成 `[script, *argv]`（真实进程里启动的脚本与它的参数；
    argparse 不给 prog 时取它的文件名作程序名），按签名调用 `main(list(argv))` 或不带参数的 `main()`（见 `_takes_argv`），main 结束时
    复原 `sys.argv`；返回值与它抛出的 SystemExit 按 `sys.exit(main(argv))` 的规则折成退出码，文字形态的退出值写到标准错误。main 抛出的
    异常是 `records` 里某一类的记进出口（见 `_execute`）。返回 (退出码或 `Raised`, 标准输出全文, 标准错误全文)。"""
    takes_argv = _takes_argv(main)

    def entry() -> object:
        saved = sys.argv
        sys.argv = [script, *argv]
        try:
            return main(list(argv)) if takes_argv else main()
        except SystemExit as exc:
            return exc.code
        finally:
            sys.argv = saved

    def finish(returned: object, stderr: io.TextIOWrapper) -> int:
        code, extra = _exit_status(returned)
        stderr.write(extra)
        return code

    return _execute(helper, _stdin_given(helper, stdin), entry, finish=finish, records=records)


def _script_of(helper: str, main: Callable[..., Any]) -> str:
    """main 入口所在脚本文件的绝对路径（执行期间的 `sys.argv[0]`）；main 不可调用，或取不到所在的文件时抛出 TypeError。"""
    if not callable(main):
        raise TypeError(f"{helper} 的入口须是可调用的 main 函数，给出的是 {main!r}")
    script = getattr(main, "__globals__", {}).get("__file__")
    if not isinstance(script, str):
        raise TypeError(f"{helper} 的入口须是定义在某个脚本文件里的 main 函数（执行期间 sys.argv[0] 是那个文件），{main!r} 取不到所在的文件")
    return os.path.abspath(script)


def main_exit(main: Callable[..., Any], argv: Sequence[str], *, stdin: bytes | int | None = None) -> Exit:
    """从一个 main 入口进入执行一次，取回整份出口（怎样取、取不到什么、三条途径怎样核，见模块头）。用于由 `sys.exit(main())` 进入的
    脚本与包入口：仓库 `tools/` 下的工具（`main(argv)` 形态，真实进程里不给 argv、由 argparse 从 sys.argv 取），与不带参数、自己读
    sys.argv 的入口（Nova Act worker 的 `run_scope.main`）。

    怎样调用按 main 的签名定：收位置参数（含 `*args`）的调用 `main(list(argv))`，不收的（不带参数，或只有仅限关键字的参数）调用
    `main()`，取不到签名的按收处理。两种入口执行期间的 `sys.argv` 相同，都是 `[main 所在脚本文件的绝对路径, *argv]`，与真实进程
    `python 脚本 argv…` 相同（真实进程里的 `sys.argv[0]` 是启动时写的那个路径，文件名相同）：不带参数的入口读到的 `sys.argv[1:]` 就是
    给出的 argv，argparse 不给 prog 时用法与报错里的程序名是脚本的文件名。main 须是定义在某个文件里的函数，取不到所在的文件时抛出
    TypeError。

    `stdin` 是标准输入：字节，或用例自己打开的可读的文件描述符（见 `cli_exit`），不给即空设备。main 的返回值与它抛出的 SystemExit
    （argparse 报错与 --help 以它结束）按真实进程 `sys.exit(main(argv))` 的规则折成退出码：None 是 0，整数原样，别的值写出它的文字到
    标准错误、以 1 退出。Ctrl-C 与三条途径上的输出让用例失败；别的异常照常抛出，至此取到的两条流写回测试进程的标准输出与标准错误。
    被守的行为就是 main 原样抛出异常、或 Ctrl-C 从 main 照常传出时，用 `raised_exit`。`cli_exit` 是它在命令行 main 上的特例。

    例：`assert main_exit(ddb_capacity.main, ["--report", str(rep), "--", "status"]) == Exit(0, "", "")`；
    `main_exit(rs.main, [], stdin=job_line)` 以 job 模式执行一次 worker 的入口
    """
    code, out, err = _main_exit("main_exit", main, argv, stdin, _script_of("main_exit", main))
    return Exit(code, out, err)


def raised_exit(main: Callable[..., Any], argv: Sequence[str], *, stdin: bytes | int | None = None,
                interrupt: bool = False) -> CallExit:
    """被守的行为就是「main 原样抛出异常」或「Ctrl-C 从 main 照常传出」时，从 main 入口进入执行一次，取回 `CallExit(结局, 标准输出,
    标准错误)`（怎样取、取不到什么、三条途径怎样核，见模块头）。命令行的 main（`gherkai_cli.__main__.main`）与别的 main 入口都把入口函数
    本身交给它，`sys.argv`、按签名调用 `main(argv)` 或 `main()`、标准输入与退出码的折算都同 `main_exit`；不同的只在出口：

    - main 抛出 Exception 时结局是 `Raised(类型, 整句)`（带着那个异常），两条流是至此写出的整份文字，不写回测试进程、不读 capsys。
    - `interrupt=True` 时 main 以 KeyboardInterrupt 结束同样记进结局（`Raised(KeyboardInterrupt, "")`，两条流照常）；不给时 Ctrl-C 照
      别的入口的规则让用例失败。
    - main 返回或抛出 SystemExit 时结局是照 `main_exit` 的规则折成的退出码（int），文字形态的退出值同样写到标准错误：用例写出的期望
      是 `Raised`，这时整份比对失败，差异里看得到 main 怎样结束。别的 BaseException 照常抛出。

    用 `call_exit(main, argv)` 取不到这种出口：它不设 `sys.argv`（不带参数、自己读 `sys.argv` 的入口读到的是测试进程的），不折算
    SystemExit，也不给标准输入。main 不可调用或取不到所在的文件时抛出 TypeError，`stdin` 不合用时见 `cli_exit`。

    例：`assert raised_exit(cli_main.main, ["run", str(feat)]) == CallExit(Raised(ValueError, "……"), "", "plan: 1 job(s) …\\n")`；
    `raised_exit(rs.main, [], stdin=job_line, interrupt=True)`
    """
    records = (Exception, KeyboardInterrupt) if interrupt else (Exception,)
    value, out, err = _main_exit("raised_exit", main, argv, stdin, _script_of("raised_exit", main), records=records)
    return CallExit(value, out, err)


def cli_exit(argv: Sequence[str], *, stdin: bytes | int | None = None) -> Exit:
    """从命令行的 main 进入执行一次 `gherkai <argv>`，取回整份出口（怎样取、取不到什么、三条途径怎样核，见模块头）。即
    `main_exit(gherkai_cli.__main__.main, argv, stdin=stdin)`，说明里以 cli_exit 自称；执行期间 `sys.argv` 是
    `[gherkai_cli/__main__.py 的绝对路径, *argv]`，与 `python -m gherkai_cli argv…` 相同（用例把 main 换成替身时同样如此）。

    `stdin` 是交给命令的标准输入，不给即空设备。给字节时命令读到这些字节、随后是文件结束。给一个用例自己打开的、可读的文件描述符
    （int，管道的读端一类）时，执行期间 0 号描述符就是它，命令起的子进程同样继承它：用例拿着写端，决定什么时候写、什么时候关（关了
    命令才读到文件结束）；执行结束后 0 号描述符复原，给出的描述符辅助不关。同一时刻只容一次执行，执行期间要写管道时从另一个线程写：

        read_end, write_end = os.pipe()
        feeder = threading.Thread(target=lambda: (os.write(write_end, "第一行\\n".encode()), os.close(write_end)))
        feeder.start()
        got = cli_exit(argv, stdin=read_end)
        feeder.join()
        os.close(read_end)

    描述符没有打开、只能写，或是 0、1、2 号描述符时抛出 ValueError，`stdin` 不是字节、描述符与 None 时抛出 TypeError，都在执行之前。

    main 的返回值与它抛出的 SystemExit（argparse 报错与 --help 以它结束）按真实进程 `sys.exit(main())` 的规则折成退出码，文字形态的
    退出值写到标准错误；Ctrl-C 与三条途径上的输出让用例失败；别的异常照常抛出。没有返回出口时，至此取到的两条流写回测试进程的标准输出
    与标准错误，用例失败时测试框架显示它们；被守的行为就是命令原样抛出异常、或 Ctrl-C 从命令照常传出时，用
    `raised_exit(gherkai_cli.__main__.main, argv)`，它把结局与两条流一起交回。部署命令同样从这里进入：
    `cli_exit(["deploy", "--prefix", "vfy-", ...])` 经 main 加载已安装的部署 provider。

    例：`assert cli_exit(["status", "r1", "--report-dir", str(reports)]) == Exit(2, "", "run r1 的……\\n")`
    """
    import gherkai_cli.__main__ as cli_main

    code, out, err = _main_exit("cli_exit", cli_main.main, argv, stdin, os.path.abspath(cli_main.__file__))
    return Exit(code, out, err)


def installed_as(monkeypatch, release: str | None) -> None:
    """把本机 gherkai 的发行版本定为 release，定在包元数据这一层：`importlib.metadata.version("gherkai")` 返回 release；release 为 None
    时它抛出 PackageNotFoundError，即 gherkai 没有装成包。CLI 读自身版本的那一层（`_installed_version`）照常执行，取不到时显示什么、写下
    什么由它决定，用例因此观察得到；别的包的版本照旧取真实的值。

    例：`installed_as(monkeypatch, None)` 之后 `cli_exit(["list-runs", "--json"])` 的顶层 cli_version 是 null。
    """
    import importlib.metadata as metadata

    real = metadata.version

    def version(name: str) -> str:
        if name != "gherkai":
            return real(name)
        if release is None:
            raise metadata.PackageNotFoundError(name)
        return release

    monkeypatch.setattr(metadata, "version", version)


# ── 公开函数、函数入口与 Lambda ──────────────────────────────────────────────

class _RaisedFields(NamedTuple):
    type: type
    message: str


class Raised(_RaisedFields):
    """一次调用抛出的异常：确切的类型与 str(异常) 的整句。与期望相等要求类型相同（不是子类）、整句相等；用例写出的期望是
    `Raised(类型, "整句")`。入口与 `outcome` 记下的是抛出的 Exception，`raised_exit(..., interrupt=True)` 另记下 KeyboardInterrupt
    （`Raised(KeyboardInterrupt, "")`）；日志记录带着的（`Logged.exc`、`LoggedBy.exc`）是那条记录里的异常，可以是任何 BaseException。
    相等、`repr` 与 `error` 的规则都相同。

    辅助取回的 `Raised`（`outcome`、`call_exit`、`raised_exit`、`logged_exit` 与 `lambda_exit` 的返回值，`Logged.exc` 与 `LoggedBy.exc`）
    另带 `error`：抛出的那个异常对象。它不是具名
    元组的一项：普通的相等、`typed` 的比较与 `repr` 都只有类型与整句。用例要核异常的字段、起因（`__cause__`）或 botocore 的 `response`
    时，先整份比 `Raised`，再从 `error` 取；用例写出的期望没有本体，`error` 为 None。留着异常对象不延长失败的那几帧的局部变量（见 `of`）。

    例：`got = outcome(store.load, run_id)`，`assert (got, Raised.of(got.error.__cause__)) == (Raised(StoreError, "……"),
    Raised(OSError, "……"))`
    """
    error: BaseException | None = None

    @classmethod
    def of(cls, error: BaseException) -> "Raised":
        """一个异常对象的 `Raised`：确切的类型、整句，`error` 是它本身。

        异常的回溯引着它经过的各帧，帧又引着各自的局部变量：留着异常对象，失败的函数持有的锁、没有冲出的文件、带终结器的对象就活到用例
        丢下 `Raised` 之后，真实进程里它们在异常被丢下时就放开了。所以这里先把它与它的起因、上下文（`__cause__`、`__context__`，异常组里的
        各个异常同此）的回溯里已经结束的各帧的局部变量当场释放（`traceback.clear_frames`；还在执行的帧不动）：在执行入口里，终结器因此在
        执行期间执行，三条途径照样看得到；异常的字段、起因与回溯的位置照样取得到。"""
        if not isinstance(error, BaseException):
            raise TypeError(f"Raised.of 收的是异常对象，给出的是 {error!r}")
        _release_finished_frames(error)
        raised = cls(type(error), str(error))
        raised.error = error
        return raised


def _release_finished_frames(error: BaseException) -> None:
    """error 与它经 `__cause__`、`__context__`、异常组连着的每一个异常，回溯里已经结束的帧的局部变量释放；还在执行的帧不动。"""
    pending: list[BaseException | None] = [error]
    seen: set[int] = set()
    while pending:
        exc = pending.pop()
        if exc is None or id(exc) in seen:
            continue
        seen.add(id(exc))
        traceback.clear_frames(exc.__traceback__)
        pending += [exc.__cause__, exc.__context__, *(exc.exceptions if isinstance(exc, BaseExceptionGroup) else ())]


def outcome(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """调用一次，返回它的返回值；抛出 Exception 时返回 `Raised(类型, 整句)`，它的 `error` 是那个异常。KeyboardInterrupt、pytest.fail
    一类的 BaseException 照常抛出。

    例：`assert outcome(parse_version, "2.0") == Raised(ValueError, "协议版本 2.0 不是整数")`
    """
    try:
        return call(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 —— 异常本身就是要比对的出口
        return Raised.of(exc)


class CallExit(NamedTuple):
    """一次函数调用的整份出口：返回值（抛出 Exception 时是 `Raised`）、整个标准输出、整个标准错误。"""
    value: Any
    out: str
    err: str


def call_exit(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> CallExit:
    """调用一次 `fn(*args, **kwargs)`，取回返回值与这一次调用写出的整个标准输出、整个标准错误（怎样取、取不到什么、三条途径怎样核，见
    模块头）。用于不经命令行、自己往两条流写字的函数：worker 与 core 里写日志行的函数、事件出口、runtime 里由几个入口共用的函数。

    三个函数入口各在什么时候用：只核返回值与两条流的用 `call_exit`；还要核日志记录的级别、logger 名与带着的异常（标准错误上只看得到
    `logging.lastResort` 写出的消息，或什么也看不到）的用 `logged_exit`；函数是 Lambda 的 handler 时用 `lambda_exit`。

    界线：函数的使用者是某条命令时（子命令的处理函数、它的渲染与提示函数、部署 provider 的各个动作），使用者看到的是那条命令的出口，
    用例从 `cli_exit` 或 `DeployRig.run` 进入；使用者是 Lambda 的 handler 时从 `lambda_exit` 进入。这些情形不用它。命令的 main 原样
    抛出异常的情形也不用它（它不设 `sys.argv`、不折算 SystemExit），用 `raised_exit`。

    fn 抛出 Exception 时返回值记为 `Raised`（带着那个异常）；SystemExit 不折成退出码（那是命令行入口的规则），与别的不是 Exception 的
    BaseException 一样照常抛出；Ctrl-C 与三条途径上的输出让用例失败。日志照真实进程的缺省规则写到标准错误，不另记。标准输入是空设备。

    例：`assert call_exit(rs.log, "worker: 连接被关闭") == CallExit(None, "", "worker: 连接被关闭\\n")`
    """
    if not callable(fn):
        raise TypeError(f"call_exit 的第一个参数须是可调用的函数，给出的是 {fn!r}")
    value, out, err = _execute("call_exit", None, lambda: fn(*args, **kwargs), records=(Exception,))
    return CallExit(value, out, err)


class LoggedBy(NamedTuple):
    """`logged_exit` 记下的一条日志记录：级别名、发出它的 logger 的名字、消息（已代入参数），带异常时是那个异常的 `Raised`（`error`
    是它本身），否则 None。"""
    level: str
    logger: str
    message: str
    exc: Raised | None


class LoggedExit(NamedTuple):
    """`logged_exit` 的整份出口：返回值（抛出 Exception 时是 `Raised`）、整个标准输出、整个标准错误、到达根 logger 的日志记录。"""
    value: Any
    out: str
    err: str
    logged: list[LoggedBy]


def logged_exit(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> LoggedExit:
    """同 `call_exit` 调用一次 `fn(*args, **kwargs)`，另交回执行期间到达根 logger 的每一条日志记录（`LoggedBy`：级别、logger 名、消息、
    异常），用于要核日志的级别与 logger 名的函数（三个函数入口各在什么时候用，见 `call_exit`）。

    返回值、两条流、三条途径、Ctrl-C 与 SystemExit 的规则都与 `call_exit` 相同，两条流是整份文字；记下记录不改变日志怎样写出：沿
    logger 链找不到处理器的 WARNING 及以上的记录照样由 `logging.lastResort` 写到标准错误（只写消息），所以同一条记录可能既在标准错误
    上、又在记录里。哪些记录到得了根：产生出来（照常由发出它的 logger 的级别决定）、且发出它的 logger 与一路上的各 logger 都向上传播的
    （不论一路上有没有处理器、处理器设了什么级别），与根上挂一个不设级别的处理器时它收到的相同；发出它的或一路上有一个 logger 不向上
    传播的记录不在其中。记录在执行期间按到达的先后记下，别的线程发出的同样算进这一次。`lambda_exit` 另在根上挂处理器、照 Lambda
    运行时的规则写出，不用这一个。

    整句取不出的记录（参数与格式对不上、参数或它带着的异常的 str() 抛出）不记下，异常不冒进 fn：这条记录照样交给各处理器，由处理器照
    真实进程的做法处置（写出「--- Logging error ---」与回溯、或在异常的位置写 `<exception str() failed>`），fn 接着往下执行。处理器
    这样报错时，标准错误里「Call stack:」之后列出的调用栈比 `call_exit` 的多出 logging 自己的几帧与记下记录的那一帧，其余相同。

    例：`assert logged_exit(store.save, result) == LoggedExit(None, "", "重试第 1 次\\n", [LoggedBy("WARNING",
    "gherkai_core.retrying", "重试第 1 次", None)])`
    """
    if not callable(fn):
        raise TypeError(f"logged_exit 的第一个参数须是可调用的函数，给出的是 {fn!r}")
    reached = _RootReached()
    value, out, err = _execute("logged_exit", None, lambda: fn(*args, **kwargs), observe=reached, records=(Exception,))
    return LoggedExit(value, out, err, list(reached.records))


class Logged(NamedTuple):
    """`lambda_exit` 记下的一条日志记录：级别名、消息（已代入参数），带异常时是那个异常的 `Raised`（`error` 是它本身），否则 None。"""
    level: str
    message: str
    exc: Raised | None


class _LambdaLog(logging.Handler):
    """收下这次调用里到达根 logger 的每一条记录，不设级别：Lambda 的 Python 运行时在根 logger 上挂自己的处理器、不设级别，各 logger
    传上来的记录都进日志（哪些记录产生出来，照常由各 logger 的级别决定）。日志行里的时刻、请求标识与回溯的文件位置每次不同，这里按要素
    记下。"""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[Logged] = []

    def emit(self, record: logging.LogRecord) -> None:
        exc = None
        if record.exc_info and record.exc_info[1] is not None:
            exc = Raised.of(record.exc_info[1])
        self.records.append(Logged(record.levelname, record.getMessage(), exc))


class LambdaExit(NamedTuple):
    """一次 handler 调用的整份出口：返回值（抛出时是 `Raised`）、标准输出的各行、标准错误的各行、日志记录。"""
    value: Any
    out: list[str]
    err: list[str]
    logged: list[Logged]


def _lines(text: str) -> list[str]:
    """按换行符切成行：只认 \\n（不认 \\r、U+2028 这类 splitlines 也当行尾的字符）；末尾的换行只结束最后一行，不另算一行空行。"""
    if not text:
        return []
    return (text[:-1] if text.endswith("\n") else text).split("\n")


def lambda_exit(handler: Callable[..., Any], *args: Any, **kwargs: Any) -> LambdaExit:
    """调用一次 Lambda handler，取回这一次调用的整份出口（怎样取、三条途径怎样核，见模块头）。

    handler 抛出 Exception 时返回值记为 `Raised`（Lambda 把它当这次调用失败）；Ctrl-C 与三条途径上的输出让用例失败，别的 BaseException
    照常抛出。标准输出与标准错误按 \\n 切成行，不筛行、不去空行。

    例：`assert lambda_exit(reconciler.handler, {"Records": [rec]}, None) == LambdaExit({"ok": True, "runs": ["run-1"]},
    ["skip: run run-1 的……"], [], [])`
    """
    log = _LambdaLog()
    value, out, err = _execute("lambda_exit", None, lambda: handler(*args, **kwargs), log=log, records=(Exception,))
    return LambdaExit(value, _lines(out), _lines(err), list(log.records))


# ── 起真实子进程 ──────────────────────────────────────────────────────────────

class WorkerExit(NamedTuple):
    """真实子进程的整份出口：退出码（被信号结束时是负的信号号）、标准输出全文、标准错误全文。`process_exit`、`novaact_worker_exit` 与
    `running_process` 的句柄按 UTF-8 严格解码两条流，是 str；`process_bytes` 与 `running_process(..., raw=True)` 的句柄不解码，是 bytes。"""
    code: int
    out: str | bytes
    err: str | bytes


# 起 worker 子进程时从测试进程继承的环境变量：解释器与模块的位置、临时目录。其余（AWS 凭证、区域、RUN_ID……）由用例显式给出，
# 结果不随执行测试的机器上设了什么而变。locale 的变量不继承：子进程在缺省 locale 下执行，与继承测试进程环境起的子进程相同（测试环境
# 在每条用例开始之前去掉它们，见 `_test_environment.py` 的 `LOCALE_SETTINGS`）
_INHERITED_ENV = ("PATH", "PYTHONPATH", "PYTHONHOME", "HOME", "TMPDIR", "SYSTEMROOT", "VIRTUAL_ENV")
# AWS SDK 缺省读的配置文件与凭证文件：`~/.aws/config`、`~/.aws/credentials`，与 botocore 另读的 boto 配置（`~/.boto`、`/etc/boto.cfg`）。
# HOME 是继承的，子进程里的 SDK 因此读得到执行测试的机器上的区域与凭证，所以都指向空设备（测试进程里同一组指向空文件，见
# `_test_environment.py` 的 `_no_real_aws_credentials`）
_AWS_FILES = ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "BOTO_CONFIG")


def worker_env(**extra: str | None) -> dict[str, str]:
    """起 worker 子进程用的环境：只继承 `_INHERITED_ENV`，关掉 EC2 实例元数据的凭证查询（不连网络），AWS 的配置文件、凭证文件与 boto
    配置指向空设备（`_AWS_FILES`：子进程里的 SDK 读不到 HOME 下 `.aws`、`.boto` 里的区域与凭证），再加上 extra；extra 给出的键以它为准，
    值为 None 的键去掉。

    例：`worker_env(RUN_ID="run-1", AWS_REGION="us-east-1", HOME=str(tmp_path))`
    """
    env = {k: v for k, v in os.environ.items() if k in _INHERITED_ENV}
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    env.update(dict.fromkeys(_AWS_FILES, os.devnull))
    for k, v in extra.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


class _KeepOpen:
    """`KEEP_OPEN` 的类，只有那一个实例。"""
    __slots__ = ()

    def __repr__(self) -> str:
        return "KEEP_OPEN"


# `running_process(..., stdin=KEEP_OPEN)`：标准输入接一条管道，写端留在句柄上，用例经 `write` 分次写、`close_stdin` 关闭；关闭之前子进程
# 读不到文件结束
KEEP_OPEN = _KeepOpen()

# 起真实子进程的几个入口与 `wait_for_path` 缺省的时限（秒）
_TIMEOUT_S = 120
# 辅助结束子进程时先发 SIGTERM，让它按自己的收尾结束，过了这么久仍没有结束再发 SIGKILL
_KILL_AFTER_S = 5
# 直接子进程结束之后等两条输出流关闭的时限：没有后代进程持有管道时，流在子进程结束之后随即关闭；它的后代进程继承了管道、一直不关时，
# 到时不再读、让用例失败，否则辅助一直不落定。两个时限与 Midscene 一侧的 KILL_AFTER_MS、STREAMS_AFTER_EXIT_MS 相同
# （engines/midscene/testing/worker-exit.mts）
_STREAMS_AFTER_EXIT_S = 2
_STREAM_NAMES = {"stdout": "标准输出", "stderr": "标准错误"}
# 处置与屏蔽都改不了的两个信号
_UNSETTABLE_SIGNALS = frozenset({signal.SIGKILL, signal.SIGSTOP})


class _Pipes:
    """在后台一直读子进程的两条输出流，各自读到文件结束为止（子进程写多少都不会堵在管道上），字节收齐在 `data` 里。`stop` 让它不再读。
    `open` 是各条流还没有读到文件结束，`done` 是读者已经结束（两条流都读完，或被 `stop`）；`changed` 在读到一块、一条流结束与读者结束时
    通知，读这几项都持着它。"""

    def __init__(self, fds: Mapping[str, int]) -> None:
        self.data = {name: bytearray() for name in fds}
        self.open = dict.fromkeys(fds, True)
        self.done = False
        self.changed = threading.Condition()
        self._fds = dict(fds)
        self._wake_r, self._wake_w = os.pipe()
        self._thread = threading.Thread(target=self._read, name="running_process 读两条输出流", daemon=True)
        self._thread.start()

    def ended(self, name: str) -> bool:
        """这条流上不会再有新的字节。"""
        return not self.open[name] or self.done

    def _read(self) -> None:
        try:
            with selectors.DefaultSelector() as selector:
                for name, fd in self._fds.items():
                    selector.register(fd, selectors.EVENT_READ, name)
                selector.register(self._wake_r, selectors.EVENT_READ, None)
                while any(self.open.values()):
                    for key, _ in selector.select():
                        if key.data is None:
                            return
                        chunk = os.read(key.fd, 65536)
                        with self.changed:
                            if chunk:
                                self.data[key.data] += chunk
                            else:
                                self.open[key.data] = False
                                selector.unregister(key.fd)
                            self.changed.notify_all()
        finally:
            with self.changed:
                self.done = True
                self.changed.notify_all()

    def wait(self, ready: Callable[[], bool], until: float) -> bool:
        """持着 `changed` 等到 ready() 为真或到 until（`time.monotonic` 的时刻），返回 ready() 最后一次的结果。"""
        with self.changed:
            while not ready():
                remaining = until - time.monotonic()
                if remaining <= 0:
                    return False
                self.changed.wait(remaining)
            return True

    def taken(self) -> tuple[bytes, bytes]:
        with self.changed:
            return bytes(self.data["stdout"]), bytes(self.data["stderr"])

    def stop(self) -> None:
        """不再读，读者结束之后返回；读者已经结束时什么也不做。"""
        if self._thread.is_alive():
            os.write(self._wake_w, b"x")
        self._thread.join()

    def close(self) -> None:
        self.stop()
        os.close(self._wake_r)
        os.close(self._wake_w)


# `ignored`、`blocked` 与 `pass_fds` 收的几种容器：漏写元组的括号时给出的单个值在入口拒绝，不交给迭代
_COLLECTIONS = (tuple, list, set, frozenset)


def _signal_set(helper: str, what: str, signums: Any) -> frozenset[int]:
    """`ignored`、`blocked` 给出的信号：要是信号的元组、列表或集合，否则抛出 TypeError；每一项都要是这个平台上的信号，且不是处置与屏蔽
    都改不了的 SIGKILL、SIGSTOP，否则抛出 ValueError。"""
    if not isinstance(signums, _COLLECTIONS):
        raise TypeError(f"{helper} 的 {what} 须是信号的元组、列表或集合，给出的是 {signums!r}")
    valid = signal.valid_signals()
    found = []
    for signum in signums:
        if type(signum) is bool or not isinstance(signum, int) or signum not in valid or signum in _UNSETTABLE_SIGNALS:
            raise ValueError(f"{helper} 的 {what} 列的须是可以设为忽略、可以屏蔽的信号（SIGKILL 与 SIGSTOP 都不行），"
                             f"给出的 {signum!r} 不是")
        found.append(signum)
    return frozenset(found)


def _signal_setup(ignored: frozenset[int], blocked: frozenset[int]) -> Callable[[], None]:
    """起子进程时在 exec 之前执行的布置：测试进程忽略着的信号设回缺省（ignored 里的除外），ignored 里的设为忽略，信号屏蔽字设成恰是
    blocked。要设回缺省的那几个在测试进程里先算好，子进程里只做这几个系统调用。"""
    to_default = [s for s in signal.valid_signals()
                  if s not in _UNSETTABLE_SIGNALS and s not in ignored and signal.getsignal(s) == signal.SIG_IGN]

    def setup() -> None:
        for signum in to_default:
            signal.signal(signum, signal.SIG_DFL)
        for signum in ignored:
            signal.signal(signum, signal.SIG_IGN)
        signal.pthread_sigmask(signal.SIG_SETMASK, blocked)

    return setup


class RunningProcess:
    """`running_process` 交回的句柄，由辅助构造：块里经它推进运行中的子进程，以 `wait` 取整份出口。取法与几种失败见模块头「真实子进程」
    一段。构造即起子进程；作为上下文管理器退出时子进程必须已经结束，否则辅助结束它、让用例失败。

    `one_shot` 为真时（`process_exit` 一类一次执行到结束的入口）超过时限抛出 subprocess.TimeoutExpired，与 subprocess.run 相同；
    `running_process` 的句柄超过时限让用例失败，说明里带至此取到的两条流。"""

    def __init__(self, helper: str, cmd: Sequence[str], *, env: Mapping[str, str] | None, cwd: str | os.PathLike | None,
                 pass_fds: Sequence[int], stdin: Any, timeout: float, raw: bool, ignored: Any, blocked: Any,
                 start_new_session: bool, one_shot: bool) -> None:
        if not (stdin is None or stdin is KEEP_OPEN or isinstance(stdin, (bytes, str))):
            raise TypeError(f"{helper} 的 stdin 须是 None、bytes、str 或 KEEP_OPEN，给出的是 {stdin!r}")
        if not isinstance(pass_fds, _COLLECTIONS):
            raise TypeError(f"{helper} 的 pass_fds 须是描述符的元组、列表或集合，给出的是 {pass_fds!r}")
        setup = _signal_setup(_signal_set(helper, "ignored", ignored), _signal_set(helper, "blocked", blocked))
        self._helper, self._cmd, self._timeout, self._raw, self._one_shot = helper, list(cmd), timeout, raw, one_shot
        self._keep_open = stdin is KEEP_OPEN
        data = stdin.encode("utf-8") if isinstance(stdin, str) else stdin if isinstance(stdin, bytes) else None
        self._lock = threading.Lock()
        self._sent: list[str] = []      # 辅助自己发出的信号（到了时限、块结束时还在、wait 等到时限），按先后
        self._expired = False           # 到了这个块的时限
        self._held = False              # 直接子进程结束之后，它的后代进程一直持有输出管道，辅助已不再读
        self._closed = False
        self._cursor = {"stdout": 0, "stderr": 0}   # wait_line 在各条流上接着往下看的位置（字节）
        self._popen = subprocess.Popen(
            self._cmd, stdin=subprocess.PIPE if self._keep_open or data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(worker_env() if env is None else env), cwd=cwd,
            pass_fds=tuple(pass_fds), start_new_session=start_new_session, preexec_fn=setup)
        self._deadline = time.monotonic() + timeout
        self._pipes = _Pipes({"stdout": self._popen.stdout.fileno(), "stderr": self._popen.stderr.fileno()})
        self._feeder = None
        if data is not None:
            self._feeder = threading.Thread(target=self._feed, args=(data,), name=f"{helper} 写标准输入", daemon=True)
            self._feeder.start()
        self._timers = [threading.Timer(timeout, self._expire)]
        self._timers[0].daemon = True
        self._timers[0].start()

    # ── 用例用的 ──

    @property
    def pid(self) -> int:
        """直接子进程的进程号。"""
        return self._popen.pid

    @property
    def running(self) -> bool:
        """直接子进程还没有结束（停住的也算还没有结束）。"""
        return self._popen.poll() is None

    def send(self, signum: int) -> None:
        """向直接子进程发一个信号；它已经结束、被回收时什么也不做。"""
        self._check()
        self._popen.send_signal(signum)

    def write(self, data: bytes | str) -> None:
        """往标准输入写 data（str 按 UTF-8 编码）并冲出，写完才返回：子进程不读、管道满了时一直等，等到块的时限时辅助结束子进程，
        写随之中止，以超时让用例失败。子进程已不再读标准输入（已结束，或关了标准输入）时抛出写入遇到的 BrokenPipeError。只用在以
        `stdin=KEEP_OPEN` 起的子进程上。"""
        self._check()
        stdin = self._open_stdin("write")
        try:
            stdin.write(data.encode("utf-8") if isinstance(data, str) else data)
            stdin.flush()
        except OSError:
            self._check()   # 写的时候到了块的时限、子进程被辅助结束：以超时结束，不以写入的错误结束
            raise

    def close_stdin(self) -> None:
        """关闭标准输入的写端，子进程随后读到文件结束。只用在以 `stdin=KEEP_OPEN` 起的子进程上，只关一次。"""
        self._check()
        self._open_stdin("close_stdin").close()

    def wait_line(self, stream: str, expected: Any = None, *, timeout: float | None = None) -> str | bytes:
        """等 stream（"stdout" 或 "stderr"）上出现与 expected 相等的一行，交回那一行。一行到换行符为止、连同换行符；流结束时末尾没有换行的
        那一段也是一行。expected 是整行的文字（raw 时是字节），或 `matching`、`matching_text` 给出的匹配对象，按 `typed` 那一层比；为 None
        时交回下一行。从上一次 wait_line 在这条流上交回的那一行之后往下看，看过的行不再看；等待期间读到的内容不丢，最后的整份出口里照样
        有。timeout 秒之内没有等到、或这条流先结束了，让用例失败；不给 timeout 时等到这个块的时限。失败的说明写出等到了哪个时限，直接
        子进程已结束时写出它的退出码，它的后代进程仍持有输出管道时写明这一点。"""
        if stream not in _STREAM_NAMES:
            raise ValueError(f"wait_line 等的流须是 'stdout' 或 'stderr'，给出的是 {stream!r}")
        wanted = bytes if self._raw else str
        if expected is not None and type(expected) is not wanted and not isinstance(expected, _Matching):
            raise TypeError(f"wait_line 的 expected 须是整行的{'字节（bytes）' if self._raw else '文字（str）'}、matching 或 matching_text "
                            f"给出的匹配对象，或 None；给出的是 {expected!r}")
        self._check()
        until, own = self._until(timeout)
        found: list[str | bytes] = []

        def ready() -> bool:
            line = self._next_line(stream, expected)
            if line is not None:
                found.append(line)
                return True
            return self._pipes.ended(stream)

        self._pipes.wait(ready, until)
        if found:
            return found[0]
        self._check()
        what = "新的一行" if expected is None else f"与 {expected!r} 相等的一行"
        if not self._pipes.open[stream]:
            self._fail(f"{self._helper} 的子进程的{_STREAM_NAMES[stream]}已经结束，没有写出{what}")
        self._fail(f"{self._helper} 的子进程在{self._waited('wait_line', timeout, own)}没有在{_STREAM_NAMES[stream]}上写出{what}"
                   f"{self._ended_clause()}")

    def wait_closed(self, *, timeout: float | None = None) -> None:
        """等两条输出流都读到文件结束（子进程这时可以还在，例如它已把输出改接到别处）。timeout 秒之内没有都结束时让用例失败；不给 timeout
        时等到这个块的时限。失败的说明同 `wait_line`。"""
        self._check()
        until, own = self._until(timeout)
        if self._pipes.wait(lambda: not any(self._pipes.open.values()), until):
            return
        self._check()
        self._fail(f"{self._helper} 的子进程在{self._waited('wait_closed', timeout, own)}没有关闭两条输出流{self._ended_clause()}")

    def wait(self, *, timeout: float | None = None) -> WorkerExit:
        """等直接子进程结束、两条输出流读完，交回整份出口。timeout 秒之内没有结束时辅助结束它（先 SIGTERM，5 秒之后仍在再 SIGKILL），
        让用例失败；不给 timeout 时等到这个块的时限。块结束之后同样可用，交回同一份出口。"""
        self._check()
        until, _ = self._until(timeout)
        try:
            self._popen.wait(max(0.0, until - time.monotonic()))
        except subprocess.TimeoutExpired:
            self._check()   # 等到了块的时限、子进程还在：以超时结束
            if self._popen.poll() is None:   # 等到了这次 wait 自己的 timeout
                self._end()
                self._settle()
                self._fail(f"{self._helper} 的子进程在 wait 等待的 {timeout} 秒之内没有结束，已向它发出 {self._signals_sent()}")
        self._check()
        self._settle()
        if self._held:
            self._fail(f"{self._helper} 的{self._held_text()}", descendants=False)
        out, err = self._pipes.taken()
        if not self._raw:
            out, err = out.decode("utf-8"), err.decode("utf-8")
        return WorkerExit(self._popen.returncode, out, err)

    # ── 块的进出 ──

    def __enter__(self) -> "RunningProcess":
        return self

    def __exit__(self, exc_type: Any, exc: BaseException | None, tb: Any) -> bool:
        failed = exc is not None
        try:
            if not failed:
                self._end_of_block()
        except BaseException:
            failed = True
            raise
        finally:
            if failed:   # 没有交回出口：至此取到的两条流写回测试进程，用例失败时测试框架显示它们
                self._abandon()
                out, err = self._pipes.taken()
                sys.stdout.write(_Captured("标准输出", out).written_back(self._helper))
                sys.stderr.write(_Captured("标准错误", err).written_back(self._helper))
            self._close()
        return False

    def _end_of_block(self) -> None:
        """块正常结束：子进程须已结束、两条流须已关闭，否则让用例失败（还在的先由辅助结束）。"""
        self._check()
        if self._popen.poll() is None:
            self._end()
            self._settle()
            self._fail(f"{self._helper} 的块结束时子进程还没有结束，已向它发出 {self._signals_sent()}")
        self._settle()
        if self._held:
            self._fail(f"{self._helper} 的{self._held_text()}", descendants=False)

    def _abandon(self) -> None:
        """块以异常结束：子进程还在时结束它，后代进程持有管道时到时不再读；这里出的错不盖住块里的异常。"""
        try:
            if self._popen.poll() is None:
                self._end()
            self._settle()
        except Exception:  # noqa: BLE001 —— 结束子进程是尽力而为，块里的异常照原样抛出
            pass

    def _close(self) -> None:
        with self._lock:
            self._closed = True
            timers = list(self._timers)
        for timer in timers:
            timer.cancel()
        self._pipes.close()
        streams = [self._popen.stdout, self._popen.stderr]
        if self._feeder is None:
            streams.append(self._popen.stdin)
        else:
            # 给出的标准输入由写它的线程关闭。子进程已结束时写入随即以 EPIPE 结束；它的后代进程继承了标准输入、不读也不关时，那个线程
            # 停在写入里，留给它（关闭它正在写的流要等它写完）
            self._feeder.join(_STREAMS_AFTER_EXIT_S)
        for stream in streams:
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()

    # ── 内部 ──

    def _feed(self, data: bytes) -> None:
        """一次写完给出的标准输入再关闭：子进程不读完就退出时写入遇到的 EPIPE 不算失败，结果仍由退出码与两条流给出（与 subprocess.run
        的 input 相同）。"""
        stdin = self._popen.stdin
        try:
            stdin.write(data)
        except BrokenPipeError:
            pass
        except OSError as exc:
            if exc.errno != errno.EINVAL:   # 子进程已经结束时有的平台给 EINVAL
                raise
        with contextlib.suppress(BrokenPipeError):
            stdin.close()

    def _open_stdin(self, method: str) -> Any:
        if not self._keep_open:
            raise RuntimeError(f"{method} 只用在以 stdin=KEEP_OPEN 起的子进程上，这个子进程的标准输入不是")
        if self._popen.stdin.closed:
            raise RuntimeError(f"标准输入已经关闭，不能再 {method}")
        return self._popen.stdin

    def _until(self, timeout: float | None) -> tuple[float, bool]:
        """等待到哪一刻：给了 timeout、且比这个块的时限早时是 (现在 + timeout, True)，否则是 (块的时限, False)。"""
        if timeout is not None:
            own = time.monotonic() + timeout
            if own < self._deadline:
                return own, True
        return self._deadline, False

    def _next_line(self, stream: str, expected: Any) -> str | bytes | None:
        """持着 `changed` 调用：从上一次看到的位置往下找与 expected 相等的一行（规则见 `wait_line`），看过的行不再看。"""
        data = self._pipes.data[stream]
        ended = self._pipes.ended(stream)
        while self._cursor[stream] < len(data):
            start = self._cursor[stream]
            end = data.find(b"\n", start)
            if end < 0:
                if not ended:
                    return None
                end = len(data) - 1
            piece = bytes(data[start:end + 1])
            line = piece if self._raw else piece.decode("utf-8")
            self._cursor[stream] = end + 1
            if expected is None or typed(line) == expected:
                return line
        return None

    def _signal(self, signum: int) -> None:
        """辅助自己向直接子进程发信号，记下发了哪个；它已经结束时不发。"""
        with self._lock:
            if self._popen.poll() is not None:
                return
            self._sent.append(signal.Signals(signum).name)
            self._popen.send_signal(signum)

    def _signals_sent(self) -> str:
        return f"{' 与 '.join(self._sent)}（退出码 {self._popen.returncode}）"

    def _expire(self) -> None:
        """到了这个块的时限（在定时器的线程里，或用例的线程先看到时在那里）：直接子进程还在时发出 SIGTERM，_KILL_AFTER_S 秒之后仍在再发
        SIGKILL。"""
        with self._lock:
            if self._expired or self._closed or self._popen.poll() is not None:
                return
            self._expired = True
        self._signal(signal.SIGTERM)
        killer = threading.Timer(_KILL_AFTER_S, self._signal, args=(signal.SIGKILL,))
        killer.daemon = True
        with self._lock:
            if self._closed:
                return
            self._timers.append(killer)
        killer.start()

    def _check(self) -> None:
        """块还开着、到了时限时照「到了时限」处理（定时器还没来得及时由这里先做）；到过时限的，随即以超时结束。"""
        if not self._closed and time.monotonic() >= self._deadline:
            self._expire()
        if self._expired:
            self._timed_out()

    def _timed_out(self) -> None:
        self._popen.wait()   # 定时器在 SIGTERM 之后 _KILL_AFTER_S 秒发出 SIGKILL
        self._settle()
        if self._one_shot:
            out, err = self._pipes.taken()
            raise subprocess.TimeoutExpired(self._cmd, self._timeout, output=out, stderr=err)
        self._fail(f"{self._helper} 的子进程超过 {self._timeout} 秒（这个块的时限）没有结束，已向它发出 {self._signals_sent()}")

    def _end(self) -> None:
        """辅助结束还在的直接子进程：先 SIGTERM，_KILL_AFTER_S 秒之内没有结束再 SIGKILL，等到它结束。"""
        self._signal(signal.SIGTERM)
        try:
            self._popen.wait(_KILL_AFTER_S)
        except subprocess.TimeoutExpired:
            self._signal(signal.SIGKILL)
            self._popen.wait()

    def _settle(self) -> None:
        """直接子进程已经结束：等两条流都读到文件结束；_STREAMS_AFTER_EXIT_S 秒之内没有都结束（后代进程持有管道）时不再读，记下这一点。"""
        if not self._pipes.wait(lambda: self._pipes.done, time.monotonic() + _STREAMS_AFTER_EXIT_S):
            self._pipes.stop()
            self._held = True

    def _waited(self, method: str, timeout: float | None, own: bool) -> str:
        """`wait_line`、`wait_closed` 失败的说明里等到了哪个时限：这次等待给出的 timeout（own 为真），或这个块的时限（没有给 timeout，
        或给出的比块剩下的时限长）。"""
        return f" {method} 等待的 {timeout} 秒之内" if own else f"这个块的时限（{self._timeout} 秒）之内"

    def _ended_clause(self) -> str:
        """`wait_line`、`wait_closed` 等到时限、等的流还开着时接在说明之后的：直接子进程已结束时是它的退出码，并限时等两条流关闭
        （`_settle`），它的后代进程仍持有输出管道的由 `_fail` 写明；子进程还在时为空（到了块的时限的已由 `_check` 以超时结束）。"""
        if self._popen.poll() is None:
            return ""
        self._settle()
        return f"，已结束（退出码 {self._popen.returncode}）"

    def _held_text(self) -> str:
        return (f"子进程已结束（退出码 {self._popen.returncode}），它的后代进程仍持有输出管道：子进程结束 {_STREAMS_AFTER_EXIT_S} 秒之后"
                "两条流仍没有都关闭")

    def _fail(self, sentence: str, *, descendants: bool = True) -> None:
        """以一句说明让用例失败，说明的末尾写出至此取到的两条流；后代进程持有管道时（descendants 为真）在两条流之前补上这一句，说明
        本身已写出子进程怎样结束，这一句不再重复退出码。"""
        import pytest

        held = (f"它的后代进程仍持有输出管道：子进程结束 {_STREAMS_AFTER_EXIT_S} 秒之后两条流仍没有都关闭。"
                if descendants and self._held else "")
        out, err = self._pipes.taken()
        if self._raw:
            shown = f"至此的标准输出是 {out!r}，标准错误是 {err!r}"
        else:
            shown = f"至此的标准输出{_Captured('标准输出', out).shown()}，标准错误{_Captured('标准错误', err).shown()}"
        pytest.fail(f"{sentence}。{held}{shown}")


@contextlib.contextmanager
def running_process(cmd: Sequence[str], *, env: Mapping[str, str] | None = None, cwd: str | os.PathLike | None = None,
                    pass_fds: Sequence[int] = (), stdin: Any = None, timeout: float = _TIMEOUT_S, raw: bool = False,
                    ignored: Sequence[int] = (), blocked: Sequence[int] = (),
                    start_new_session: bool = False) -> collections.abc.Iterator[RunningProcess]:
    """起一个真实子进程执行 cmd，在块里与它交互，以句柄的 `wait` 取整份出口（取法、几种失败与取不到的见模块头「真实子进程」一段）。

    stdin 不给时接空设备（读到的是空输入）；是 bytes 或 str（按 UTF-8 编码）时一次写完再关；是 `KEEP_OPEN` 时保持开着，由用例经句柄的
    `write` 分次写、`close_stdin` 关闭。env 不给时用 `worker_env()`。pass_fds 里的描述符交给子进程、在子进程里同号可用，辅助不替用例关
    它们。timeout 是整个块的时限（秒），从起子进程算起，缺省与 `process_exit` 相同。raw 为真时两条流不解码：出口与 `wait_line` 交回的行
    都是 bytes。子进程以缺省的信号处置与空的信号屏蔽字起，ignored 里的信号设为忽略、blocked 里的屏蔽；start_new_session 为真时子进程在
    新的会话里（`setsid`）。pass_fds、ignored 与 blocked 收元组、列表或集合，给出单个值时抛出 TypeError。

    例：
        with running_process([sys.executable, "-c", script], stdin=KEEP_OPEN) as proc:
            proc.wait_line("stdout", "ready\\n")
            proc.write("go\\n")
            proc.close_stdin()
            got = proc.wait()
        assert got == WorkerExit(0, "ready\\ndone\\n", "")
    """
    with RunningProcess("running_process", cmd, env=env, cwd=cwd, pass_fds=pass_fds, stdin=stdin, timeout=timeout, raw=raw,
                        ignored=ignored, blocked=blocked, start_new_session=start_new_session, one_shot=False) as proc:
        yield proc


def wait_for_path(path: str | os.PathLike, *, timeout: float = _TIMEOUT_S) -> None:
    """等到 path 存在（子进程写下的就绪文件、停点文件），每 10 毫秒看一次；timeout 秒之内没有出现即让用例失败，说明里是解析之后的
    绝对路径。它只看路径，不看写下文件的子进程：子进程在写下文件之前就结束时，要等满 timeout 才失败，说明里也没有子进程的两条流。"""
    deadline = time.monotonic() + timeout
    while not os.path.exists(path):
        if time.monotonic() >= deadline:
            import pytest

            pytest.fail(f"wait_for_path 等待的 {timeout} 秒之内 {os.path.realpath(path)} 没有出现")
        time.sleep(0.01)


def _run_once(helper: str, cmd: Sequence[str], *, stdin: bytes | str | None, env: Mapping[str, str] | None,
              cwd: str | os.PathLike | None, timeout: float, pass_fds: Sequence[int], raw: bool) -> WorkerExit:
    if stdin is KEEP_OPEN:
        raise TypeError(f"{helper} 一次执行到结束，stdin 须是 None、bytes 或 str；要分次写标准输入时用 running_process")
    with RunningProcess(helper, cmd, env=env, cwd=cwd, pass_fds=pass_fds, stdin=stdin, timeout=timeout, raw=raw, ignored=(),
                        blocked=(), start_new_session=False, one_shot=True) as proc:
        return proc.wait()


def process_exit(cmd: Sequence[str], *, stdin: bytes | str | None = None, env: Mapping[str, str] | None = None,
                 cwd: str | os.PathLike | None = None, timeout: float = _TIMEOUT_S, pass_fds: Sequence[int] = ()) -> WorkerExit:
    """起一个真实子进程执行 cmd，等它结束，取回整份出口，两条流按 UTF-8 严格解码（不是 UTF-8 时抛出 UnicodeDecodeError）。stdin 为 None
    时接空设备（读到的是空输入），bytes 或 str（按 UTF-8 编码）一次写完再关；env 为 None 时用 `worker_env()`；pass_fds 里的描述符交给
    子进程、在子进程里同号可用，辅助不替用例关它们。超过 timeout 秒没有结束即抛出 subprocess.TimeoutExpired（子进程先收到 SIGTERM，5 秒
    之后仍在再收到 SIGKILL）。子进程的信号处置、它的后代进程仍持有输出管道时怎样，见模块头「真实子进程」一段。"""
    return _run_once("process_exit", cmd, stdin=stdin, env=env, cwd=cwd, timeout=timeout, pass_fds=pass_fds, raw=False)


def process_bytes(cmd: Sequence[str], *, stdin: bytes | str | None = None, env: Mapping[str, str] | None = None,
                  cwd: str | os.PathLike | None = None, timeout: float = _TIMEOUT_S, pass_fds: Sequence[int] = ()) -> WorkerExit:
    """与 `process_exit` 相同，只是两条流不解码：交回的 `WorkerExit` 里是原样的 bytes。被测行为就是流上的字节时用它（`PYTHONIOENCODING`
    设成 latin-1、iso2022_jp、utf-16 一类时写出的字节，写到流上的转义）；要比的是文字时用 `process_exit`，不是 UTF-8 的字节在那里抛出。

    例：`assert process_bytes(cmd, env=worker_env(PYTHONIOENCODING="latin-1")) == WorkerExit(0, b"caf\\xe9\\n", b"")`
    """
    return _run_once("process_bytes", cmd, stdin=stdin, env=env, cwd=cwd, timeout=timeout, pass_fds=pass_fds, raw=True)


def novaact_worker_exit(*args: str, stdin: bytes | str | None = None, env: Mapping[str, str] | None = None,
                        cwd: str | os.PathLike | None = None, timeout: float = _TIMEOUT_S, pass_fds: Sequence[int] = ()) -> WorkerExit:
    """以真实子进程执行 Nova Act 的 worker（`python -m gherkai_worker_novaact <args>`，与 CLI 起它的入口相同），取回整份出口。stdin、env、
    cwd、超时与 pass_fds 同 `process_exit`。不设 EVENTS_FD 时事件写到标准输出，可以交给 `json_lines` 逐行读；设了时把那个描述符经
    pass_fds 交给它。

    例：`assert novaact_worker_exit(stdin=b"") == WorkerExit(0, '{"type": "scope_done", ...}\\n', "worker: precheck failed — …\\n")`
    """
    return process_exit([sys.executable, "-m", "gherkai_worker_novaact", *args], stdin=stdin, env=env, cwd=cwd, timeout=timeout,
                        pass_fds=pass_fds)


# ── 比较：按确切类型的相等，按要素比的期望，--json 的标准输出与逐行 JSON 的读法 ──

def _same(actual: Any, expected: Any) -> bool:
    """`typed` 的那一层相等，actual 是取回的值、expected 是期望：两边的确切类型相同（子类不认）且各部分按同一规则相等。期望里的匹配对象
    （`matching`、`matching_text`）把 actual 里对应的那一处交给它的判定函数；匹配对象出现在 actual 里即抛出 TypeError。数据类比全部字段
    （声明为不参与相等的也比）；字典比键的集合与各值，键也按确切类型比，不比键的先后；列表、元组与具名元组按序比（`Raised` 是具名元组，
    它带着的异常本体不是一项，不在比较之内）；集合的元素按确切类型配对；浮点数比 repr（同一个值只有一种 repr，-0.0 与 0.0 的不同，NaN 与
    NaN 的相同）；datetime 除了 `==`（带时区的只比时间点）另比 `utcoffset()`，同一时间点换了时区偏移的不等；其余的值类型相同之后按
    `==` 比。嵌在 actual 里的比较对象（如 `json_doc` 读出的值）按它自己的规则比，嵌在期望里的取它
    包着的值。`parse_table` 解析出的折行的格（`FoldedCell`）按它自己的规则比：期望是确切的 str 时，放进同样宽的列里折出同样的各行即相等；
    期望里的匹配对象拿到的是这一格的文字（`FoldedCell` 推回的那一种读法，确切类型是 str）。"""
    if isinstance(actual, _Matching):
        raise TypeError(f"按要素比的匹配对象 {actual!r} 只写在期望一侧，这里出现在取回的值里")
    if isinstance(expected, _Matching):
        judged = _unwrapped(actual)
        return expected.holds_for(str(judged) if isinstance(judged, FoldedCell) else judged)
    if isinstance(actual, _Typed):
        return type(actual).__eq__(actual, expected)
    if isinstance(expected, _Typed):
        return _same(actual, expected.value)
    if isinstance(actual, FoldedCell):
        return (type(expected) is str or isinstance(expected, FoldedCell)) and FoldedCell.__eq__(actual, expected)
    if type(actual) is not type(expected):
        return False
    if dataclasses.is_dataclass(actual) and not isinstance(actual, type):
        return all(_same(getattr(actual, f.name), getattr(expected, f.name)) for f in dataclasses.fields(actual))
    if isinstance(actual, dict):
        expected_keys = {key: key for key in expected}  # 先按 `==` 找到期望里对应的键，再按确切类型核它
        return len(actual) == len(expected) and all(
            key in expected_keys and _same(key, expected_keys[key]) and _same(item, expected[expected_keys[key]])
            for key, item in actual.items())
    if isinstance(actual, (list, tuple)):
        return len(actual) == len(expected) and all(_same(x, y) for x, y in zip(actual, expected))
    if isinstance(actual, (set, frozenset)):
        expected_members = {member: member for member in expected}
        return len(actual) == len(expected) and all(
            member in expected_members and _same(member, expected_members[member]) for member in actual)
    if isinstance(actual, float):
        return repr(actual) == repr(expected)
    if isinstance(actual, datetime.datetime):   # 带时区的时刻按时间点相等之外，另比时区偏移；不带时区的偏移都是 None
        return actual == expected and actual.utcoffset() == expected.utcoffset()
    return bool(actual == expected)


def _unwrapped(value: Any) -> Any:
    return value.value if isinstance(value, _Typed) else value


class _Typed:
    """`typed` 给出的比较对象：包着的是取回的值，与另一个值（期望）相等，当且仅当两者按 `_same` 相等（期望也包成比较对象时取它包着的
    值）。显示的是包着的值。"""
    __slots__ = ("value",)
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, value: Any) -> None:
        self.value = value

    def __eq__(self, other: object) -> bool:
        return _same(self.value, other)

    def __repr__(self) -> str:
        return repr(self.value)


def typed(value: Any) -> _Typed:
    """包成按确切类型比的对象：`None`、`bool`、`int`、`float`、`str`、`Decimal`、枚举成员各不相等（`False` 与 `0`、`2` 与 `2.0`、
    `Status.PASSED` 与 `"passed"` 都分得开），浮点数按 repr 比：分出 -0.0，NaN 与 NaN 相等（普通的相等里两个 NaN 不等）；字典、列表、
    元组、具名元组、集合与数据类逐层比，每一层取确切的类型，子类不认；字典不比键的先后；datetime 另比时区偏移（带时区的两个时刻是同一
    时间点、偏移不同时不等）。Python 的普通相等把前面这些不同类型的值都算相等，读回的记录被改写了类型或时区时照不出。
    `parse_table` 解析出的折行的格按它自己的规则比（见 `_same`），所以 `typed(parse_table(text, folded=…)) == Table(…)` 照常可用。包着的是
    取回的值，另一边是期望：期望里按要素比的部分写成 `matching` 或 `matching_text`，交给它判定。期望一侧经生产数据类自己的构造函数造出
    时，构造期的改写（`__post_init__` 一类）对两边同样生效、比不出来：这时把取回的实例经 `fields_of` 读成字段的字典，期望写字面量。

    例：`assert typed(store.load_run_state(run_id)) == typed(RunState(...))`。另一边不包时同样按这一层比：`typed(实际) == 期望`。
    """
    return _Typed(value)


def fields_of(instance: Any) -> dict[str, Any]:
    """把一个数据类实例读成「字段名 → 取值」的字典：全部字段（声明为不参与相等的、不经 `__init__` 的也在内），只读一层，取值原样，不递归
    读里面的数据类。用例写 `typed(fields_of(实际)) == {"字段": 字面量, …}`，期望不经生产的构造函数，构造期对取值的改写因此比得出来。
    不是数据类的实例（含数据类本身）时抛出 TypeError。

    例：`assert typed(fields_of(store.load_run_state(run_id))) == {"run_id": "r1", "status": RunStatus.RUNNING, "jobs": {...}}`
    """
    if not dataclasses.is_dataclass(instance) or isinstance(instance, type):
        raise TypeError(f"fields_of 读的是数据类的实例，给出的是 {instance!r}")
    return {field.name: getattr(instance, field.name) for field in dataclasses.fields(instance)}


class _Matching:
    """期望里按要素比的一处，由 `matching` 与 `matching_text` 给出（规则见模块头「按要素比」条）。`typed`、`json_doc` 与 `json_lines` 的
    比较遇到它时调用 `holds_for`；不经这三种比较、直接用 `==` 与一个值相比时抛出 TypeError：普通的相等分不出确切的类型，按要素比只在
    这三种比较里判定。`repr` 是给出的说明。"""
    __slots__ = ("description", "predicate")
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, description: str, predicate: Callable[[Any], Any]) -> None:
        if type(description) is not str:
            raise TypeError(f"matching 的说明须是一句文字（str），给出的是 {description!r}")
        if not callable(predicate):
            raise TypeError(f"matching 的判定须是可调用的函数，给出的是 {predicate!r}")
        self.description, self.predicate = description, predicate

    def holds_for(self, value: Any) -> bool:
        """取回的那一处 value 合不合这个期望：判定函数返回真值即合，抛出 Exception 算不合。"""
        try:
            return bool(self.predicate(value))
        except Exception:  # noqa: BLE001 —— 判定函数抛出算不相等
            return False

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _Typed):   # `期望 == typed(实际)` 这种写法：交给那个比较对象，按同一层比
            return type(other).__eq__(other, self)
        raise TypeError(f"按要素比的期望 {self.description} 只在 typed、json_doc 与 json_lines 的比较里判定，不与 {other!r} 直接相比："
                        "把取回的值包成 typed(…) 再比")

    def __repr__(self) -> str:
        return self.description


def matching(description: str, predicate: Callable[[Any], Any]) -> _Matching:
    """期望里按要素比的一处：用例固定不了的部分（真实子进程里的时刻、耗时、随机标识）写成它。`typed`、`json_doc` 与 `json_lines` 的比较
    把取回的那一处交给 predicate，返回真值即相等，抛出异常算不相等（取回的值类型不对时判定函数多半抛出，同样算不相等）；其余部分照旧
    按确切类型比。description 是它的 `repr`，失败时的差异里显示它。只写在期望一侧。

    例：`assert json_doc(meta, end="") == {"created_at": matching("<带时区的时刻>", lambda t: datetime.fromisoformat(t).tzinfo is not None),
    ...}`
    """
    return _Matching(description, predicate)


def matching_text(pattern: str) -> _Matching:
    """按正则整串匹配的字符串：取回的那一处须恰是 str，且 `re.fullmatch(pattern, …)` 匹配。说明是 `<整串匹配 pattern 的字符串>`。正则
    写错时在这里抛出 re.error。

    例：`assert json_doc(got.out) == {"run_id": matching_text(r"\\d{8}T\\d{6}Z-[0-9a-f]{6}"), ...}`
    """
    compiled = re.compile(pattern)
    return _Matching(f"<整串匹配 {pattern!r} 的字符串>",
                     lambda value: type(value) is str and compiled.fullmatch(value) is not None)


_JSON_SCALARS = (str, int, float, bool, type(None))


def _check_json(value: Any, path: str) -> None:
    """期望里只许出现 JSON 读得出的类型（各取确切的类型）与按要素比的匹配对象（交给它判定），出现别的即抛出 TypeError，说明里给出它在
    期望里的位置。"""
    kind = type(value)
    if kind is _Matching:
        return
    if kind is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError(f"{path}里的键 {key!r} 是 {type(key).__qualname__}；JSON 对象的键只有 str")
            _check_json(item, f"{path}[{key!r}]")
    elif kind is list:
        for i, item in enumerate(value):
            _check_json(item, f"{path}[{i}]")
    elif kind is float and not math.isfinite(value):
        raise TypeError(f"{path} 是 {value!r}；标准 JSON 里没有非有限的数")
    elif kind not in _JSON_SCALARS:
        raise TypeError(f"{path} 是 {kind.__qualname__}：{value!r}；JSON 读出的值只有 dict、list、str、int、float、bool 与 None 七种类型")


class _JsonValue(_Typed):
    """`json_doc` 与 `json_lines` 读出的值：与期望按 `typed` 那一层相等。读出的一侧只可能是 JSON 的七种类型，期望里出现别的类型就是期望
    写错了：按内容算相等会让它冒充 JSON 值，按类型算不等会显示两份看起来一样的值，所以比较时抛出 TypeError、指出它在期望里的位置。期望里
    按要素比的匹配对象不在此列，交给它判定。"""
    __slots__ = ()

    def __eq__(self, other: object) -> bool:
        expected = _unwrapped(other)
        _check_json(expected, "期望")
        return _same(self.value, expected)


class _JsonLines(_JsonValue, collections.abc.Sequence):
    """`json_lines` 读出的各行。与写出的期望（各行的值的列表）相比时同 `json_doc` 读出的值：先查整份期望，出现 JSON 没有的类型即抛出
    TypeError、路径里带项的下标（`期望[1]['a']`），再按 `typed` 那一层比。期望是 list 之外的序列（元组）同样抛出：读出的一侧只是列表。

    仍是列表的样子：它是一个 `collections.abc.Sequence`，`len`、下标、遍历、`in` 与 `index` 照常可用，取到的每一项是那一行读出的值
    （`json_doc` 读出的那种比较对象，同样按确切类型比），切片仍是这种对象；读出的普通值的列表在 `.value`。是 Sequence 也使比较失败时
    pytest 照序列的规则指出第几项不同。"""
    __slots__ = ()

    def __len__(self) -> int:
        return len(self.value)

    def __iter__(self):
        return (_JsonValue(item) for item in self.value)

    def __getitem__(self, index: int | slice) -> _JsonValue:
        if isinstance(index, slice):
            return _JsonLines(self.value[index])
        return _JsonValue(self.value[index])


_JSON_WHITESPACE = " \t\n\r"


def _reject_constant(name: str) -> None:
    raise ValueError(f"标准 JSON 里没有 {name}")


def _without_repeated_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """读 JSON 对象时拒绝重复的键：`json.loads` 对重复的键取后一个值，别的读法可能取前一个，同一份文本读出的值就不唯一。"""
    keys = [key for key, _ in pairs]
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        raise ValueError(f"同一个对象里的键重复出现：{repeated}")
    return dict(pairs)


def _one_value(text: str) -> _JsonValue:
    """text 恰是一个标准 JSON 值：开头与末尾不是 JSON 的空白（空格、制表符、换行、回车），值之后没有别的文字，没有 NaN 一类字面量，同一个
    对象里没有重复的键；不是时抛出 ValueError。值内部的空白、键的先后、字符串的转义写法与同一个数的不同写法读出的是同一个值。"""
    if text[:1] and text[0] in _JSON_WHITESPACE:
        raise ValueError("开头有空白")
    if text[-1:] and text[-1] in _JSON_WHITESPACE:
        raise ValueError("值之后有空白")
    return _JsonValue(json.loads(text, object_pairs_hook=_without_repeated_keys, parse_constant=_reject_constant))


def _shown(text: str) -> str:
    return repr(text) if len(text) <= 400 else f"{text[:200]!r} …… {text[-200:]!r}"


def json_lines(text: str) -> _JsonLines:
    """把一段逐行写 JSON 的输出（事件、自述、记录）读成各行的值：每一行恰是一个完整的标准 JSON 值，行首与行尾不许有空白（回车也算）；
    空行、不是 JSON 的行、NaN 一类字面量、对象里重复的键与没有以换行结尾的末行都抛出 ValueError（不跳过）。读出的对象直接与写出的期望
    （各行的值的列表）相比，同 `json_doc`：先查整份期望，再按确切类型逐项比；它是一个序列，`len`、下标与遍历照常（见 `_JsonLines`）。
    Midscene 一侧的 `jsonLines`（engines/midscene/testing/worker-exit.mts）是同一种读法：跨语言夹具
    engines/fixtures/json-lines-cases.json 的每一条，两侧接受与否相同、接受时读出的值相同。

    例：`assert json_lines(exit.out) == [{"type": "scope_done", "scopeId": "unknown", ...}]`
    """
    if text and not text.endswith("\n"):
        raise ValueError(f"输出的末行没有以换行结尾：{text[-200:]!r}")
    values = []
    for i, line in enumerate(_lines(text), 1):
        try:
            values.append(_one_value(line).value)
        except ValueError as exc:
            raise ValueError(f"第 {i} 行不是一个完整的 JSON 值（{exc}）：{line!r}") from None
    return _JsonLines(values)


def json_doc(text: str, *, end: str = "\n") -> _JsonValue:
    """把命令 --json 的整个标准输出读成一个值。输出须恰是一个标准 JSON 值加一个换行：开头没有空白，值之后只有这一个换行；多出的空行、
    第二份文档、末尾的 `\\r\\n`、末尾缺换行、NaN 一类字面量与同一个对象里重复的键都抛出 ValueError。值内部的空白（缩进、换行）、键的
    先后、字符串的转义写法（不成对的代理项写成的 `\\ud800`，不是 UTF-8 的输出流上只写 ASCII 时的转义）与同一个数的不同写法都不在比较
    之内：读 --json 的一方拿到的是值。读回被测代码写下的 JSON 记录文件（`run_meta.json`、`run_state.json`、`jobs/*.json`、
    `evidence.json`）用同一读法，这些文件末尾没有换行，给 `end=""`。

    返回的对象与写出的期望直接相比，按 `typed` 那一层的确切类型：`false` 与 `0`、`2` 与 `2.0` 都分得开。期望里出现 JSON 没有的类型
    （元组、具名元组、数据类、枚举成员、`Decimal`、字典或列表的子类、集合、非有限的数、不是字符串的键）时比较抛出 TypeError，说明里
    给出它在期望里的位置；按要素比的部分（时刻、耗时、随机标识）写成 `matching` 或 `matching_text`。读出的值本身在 `.value`，要从中
    取出一项另作比较时用它。

    例：`assert (got.code, json_doc(got.out), got.err) == (0, {"run_id": "r1", ...}, "")`；
    `assert json_doc((run_dir / "run_meta.json").read_bytes().decode("utf-8"), end="") == {...}`
    """
    if not text.endswith(end):
        raise ValueError(f"末尾不是 {end!r}：{_shown(text)}")
    try:
        return _one_value(text[:len(text) - len(end)])
    except ValueError as exc:
        raise ValueError(f"不是恰好一个标准 JSON 值{f'加 {end!r}' if end else ''}（{exc}）：{_shown(text)}") from None


_TRACEBACK_HEADER = "Traceback (most recent call last):"
_FRAME_HEADER = re.compile(r'  File "[^"\n]*", line \d+, in .+')
_FRAMES_MARK = "  <各帧>"   # 一段回溯的各帧换成的那一行


def _frames_elided_in(lines: list[str]) -> list[str]:
    """`frames_elided` 对各行做的那一步：每段回溯的帧换成 `_FRAMES_MARK` 一行，其余各行原样、先后不变。"""
    kept: list[str] = []
    state = None   # None：不在回溯里；"header"：刚读过标题、还没有帧；"frames"：在帧里
    for line in lines:
        if state is None:
            kept.append(line)
            if line == _TRACEBACK_HEADER:
                state = "header"
        elif _FRAME_HEADER.fullmatch(line):
            if state == "header":
                kept.append(_FRAMES_MARK)
            state = "frames"
        elif state == "header":
            raise ValueError(f"回溯的标题之后不是帧：{line!r}")
        elif line.startswith("    "):
            continue   # 帧里的源码行与标出位置的行
        elif line and not line[0].isspace() and line != _TRACEBACK_HEADER:
            kept.append(line)   # 异常行：这段回溯到此为止
            state = None
        else:
            raise ValueError(f"回溯的帧里有别的形态的行：{line!r}")
    if state is not None:
        raise ValueError("最后一段回溯没有异常行")
    return kept


def frames_elided(text: str | list[str]) -> str | list[str]:
    """读带回溯的出口：把文本里每段回溯的各帧换成一行固定的标记 `"  <各帧>"`，其余原样。帧的行（文件位置、源码行与标出位置的行）随
    安装位置与解释器版本而变，写不成字面量；换成标记之后，出口与写出的期望整份相等。用例把取回的出口经它读一遍，期望照它读出的样子
    写：`frames_elided(got.err) == "处理失败\\nTraceback (most recent call last):\\n  <各帧>\\nValueError: x\\n"`。

    只动 `Traceback (most recent call last):` 与紧随其后的异常行之间的帧：每一帧以 `  File "…", line N, in …` 起头，其后是以四个空格
    起头的行。回溯之外的行原样留下（以空格起头的也是）；链式回溯（「During handling of the above exception…」「The above exception was
    the direct cause…」之后的又一段）各段分别处理；异常行之后的续行（多行的整句、附注）在回溯之外。帧的形态不对时抛出 ValueError：
    标题之后不是帧、帧里出现别的形态的行（空行、以两个空格起头的说明行一类）、最后一段回溯没有异常行。异常组的回溯（各行以「  |」或
    「  +」起头）不在此列，原样留下。

    text 是整份文字时按 \\n 切行，读出的仍是整份文字（末尾的换行照旧）；是各行的列表（`lambda_exit` 的两条流）时读出各行的列表。

    例：`assert (got.value, frames_elided(got.out), got.err, got.logged) == (Raised(...), [..., "  <各帧>", ...], [], [])`
    """
    if isinstance(text, str):
        return "\n".join(_frames_elided_in(text.split("\n")))
    if isinstance(text, list) and all(isinstance(line, str) for line in text):
        return _frames_elided_in(text)
    raise TypeError(f"frames_elided 读的是整份文字或各行文字的列表，给出的是 {text!r}")


# ── 调用的边界：发出的请求、文件操作、起进程与目录快照 ────────────────────────

class AwsRequest(NamedTuple):
    """经 botocore 发出的一个请求：服务名、操作名、请求参数。"""
    service: str
    operation: str
    params: dict


def aws_requests(monkeypatch) -> list[AwsRequest]:
    """从这一刻起记下测试进程经 botocore 发出的每一个请求，按发出的先后；moto 与替身端点上的请求同样经过这一层，各种客户端（资源层的
    Table、直接用 client、分页器）都在这里汇合。返回的列表随请求增长，用例取整份序列比对、不筛请求；比对之前另读记录的那几次请求同样
    会记进来，所以先取下要比的那一段（`list(requests)`）再读记录。

    例：`requests = aws_requests(monkeypatch)` …… `assert requests == [AwsRequest("dynamodb", "GetItem", {"TableName": …, …})]`
    """
    import botocore.client

    requests: list[AwsRequest] = []
    real = botocore.client.BaseClient._make_api_call

    def _make_api_call(client, operation_name, api_params):
        requests.append(AwsRequest(client.meta.service_model.service_name, operation_name, dict(api_params)))
        return real(client, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)
    return requests


# 文件操作与起进程的记录都挂在一个进程级的审计钩子上（加上之后去不掉）：没有记录正在观察时它什么也不做。辅助自己的文件操作（取出口用的
# 临时文件、`tree` 的读取）与钩子自己引起的事件不进钩子
_AUDIT_HOOK_ADDED = False
_AUDIT_LOCK = threading.Lock()
_IN_HOOK = threading.local()


def _ensure_audit_hook() -> None:
    global _AUDIT_HOOK_ADDED
    with _AUDIT_LOCK:
        if not _AUDIT_HOOK_ADDED:
            sys.addaudithook(_audit)
            _AUDIT_HOOK_ADDED = True


@contextlib.contextmanager
def _helper_own_operations():
    """块里这个线程的文件操作与起进程是辅助自己的，不进任何记录。"""
    before = getattr(_IN_HOOK, "active", False)
    _IN_HOOK.active = True
    try:
        yield
    finally:
        _IN_HOOK.active = before


def _audit(event: str, args: tuple) -> None:
    if (not _FILE_RECORDERS and not _SPAWN_RECORDERS) or getattr(_IN_HOOK, "active", False):
        return
    if event in _SPAWN_EVENTS:
        if _SPAWN_RECORDERS:
            _spawn_event(event, args)   # 拒绝起进程时抛出，这次起进程就此中止
        return
    if not _FILE_RECORDERS or event not in _FILE_EVENTS:
        return
    _IN_HOOK.active = True
    try:
        _file_event(event, args)        # 按描述符给出、指向观察的目录之下的操作抛出，这次操作就此中止
    finally:
        _IN_HOOK.active = False


# ---- 文件操作 ----

class FileOp(NamedTuple):
    """观察的目录之下的一次文件操作：种类、路径、细节。路径相对于观察的目录、按调用时给出的名字取（POSIX 写法，目录本身是 "."），
    不解析其中的符号链接：经链接打开的文件按它在目录里的名字记；改名与建链接的另一端在观察的目录之外时写成绝对路径。

    种类与细节：
    - open：打开文件（内建 open、io.open、os.open，tempfile 建临时文件同此）；opendir：带 O_DIRECTORY 的打开。细节是打开的标志，按名字
      以 `|` 连接，访问方式在前（`O_RDONLY`、`O_WRONLY|O_CREAT|O_TRUNC`、`O_WRONLY|O_CREAT|O_APPEND`、`O_RDWR|O_CREAT|O_EXCL`），
      opendir 不另写 O_DIRECTORY；解释器给每次打开都加上的 O_CLOEXEC 不写，名字之外的位写成十六进制。
    - scandir、listdir：列举目录（pathlib 的 iterdir、glob、rglob 都经 os.scandir），细节为空。
    - sqlite：SQLite 的连接，细节是 URI 的查询串（如 `mode=ro`），不经 URI 连接时为空。
    - rename（os.rename 与 os.replace）：路径是原名，细节是新名。remove、rmdir：细节为空。mkdir、chmod：细节是给出的权限（八进制，如
      `0o700`）。symlink：路径是新建的链接，细节是链接的目标（原样）。link：路径是新建的名字，细节是原有的那一个。truncate：细节是截到的
      长度。utime：细节是给出的时刻，没有给出（取当前时刻）时为空。"""
    kind: str
    path: str
    detail: str = ""


class DescriptorRelativeOperation(AssertionError):
    """按描述符给出、目标落在观察的目录之下（或查不出落在哪里）的一次文件操作：记录取不到它的名字。"""


class _FileRecorder:
    def __init__(self, root: str | os.PathLike) -> None:
        given = os.fspath(root)
        self.roots = tuple(dict.fromkeys((os.path.abspath(given), os.path.realpath(given))))
        self.ops: list[FileOp] = []
        self.violations: list[str] = []

    def name_of(self, target: object) -> str | None:
        """target 在观察的目录之下时它的相对路径（按给出的名字，不解析符号链接），否则 None。"""
        full = os.path.abspath(os.fsdecode(os.fspath(target)))
        for root in self.roots:
            if full == root:
                return "."
            if full.startswith(root.rstrip(os.sep) + os.sep):
                return os.path.relpath(full, root).replace(os.sep, "/")
        return None

    def covers_resolved(self, resolved: str | None) -> bool:
        """一个按描述符查出的目标（已解析的绝对路径）在不在观察的目录之下；查不出时按在算。"""
        if resolved is None:
            return True
        return any(resolved == root or resolved.startswith(root.rstrip(os.sep) + os.sep) for root in self.roots)


_FILE_RECORDERS: list[_FileRecorder] = []
_FILE_EVENTS = frozenset({"open", "os.scandir", "os.listdir", "sqlite3.connect", "os.rename", "os.remove", "os.mkdir", "os.rmdir",
                          "os.symlink", "os.link", "os.truncate", "os.chmod", "os.utime"})
# 打开的标志按这个先后写出（O_SYNC 在 O_DSYNC 之前：有的平台上前者含后者的位）；这个平台没有的跳过
_OPEN_FLAG_NAMES = tuple(name for name in ("O_CREAT", "O_EXCL", "O_TRUNC", "O_APPEND", "O_NOFOLLOW", "O_NONBLOCK", "O_SYNC", "O_DSYNC",
                                           "O_NOCTTY") if getattr(os, name, 0))
_os_open_before = os.open   # 第一个记录开始观察时的 os.open：`_guarded_os_open` 转交给它
_OS_OPEN_GUARD_USERS = 0


def _flags_text(flags: int) -> str:
    access = flags & os.O_ACCMODE
    names = [{os.O_RDONLY: "O_RDONLY", os.O_WRONLY: "O_WRONLY"}.get(access, "O_RDWR")]
    rest = flags & ~os.O_ACCMODE & ~getattr(os, "O_CLOEXEC", 0) & ~getattr(os, "O_DIRECTORY", 0)
    for name in _OPEN_FLAG_NAMES:
        bit = getattr(os, name)
        if rest & bit == bit:
            names.append(name)
            rest &= ~bit
    if rest:
        names.append(hex(rest))
    return "|".join(names)


def _descriptor_path(fd: int) -> str | None:
    """描述符此刻指向的路径（已解析）；这个平台查不出或描述符已不可用时为 None。"""
    try:
        if sys.platform == "darwin":
            import fcntl

            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)
            return os.fsdecode(raw.split(b"\0", 1)[0])
        return os.readlink(f"/proc/self/fd/{fd}")
    except (OSError, ValueError):
        return None


def _refuse_if_observed(what: str, target: str | None, where: str) -> None:
    """一次按描述符给出的操作的目标（已解析的绝对路径，查不出时为 None）落在某个记录观察的目录之下、或查不出时，记为违规并抛出；
    落在别处的不管。where 是写进说明的那一句（目标在哪里、描述符指向哪里）。"""
    hit = [rec for rec in list(_FILE_RECORDERS) if rec.covers_resolved(target)]
    if not hit:
        return
    message = (f"{what}：按描述符给出，{where}。记录取不到这次操作的名字。被观察的代码里有按描述符的文件操作时，这一段不能用 "
               "file_ops 观察")
    for rec in hit:
        rec.violations.append(message)
    raise DescriptorRelativeOperation(message)


def _given_name(path: object) -> str | None:
    """调用时给出的名字（文字）；不是名字（描述符或别的类型）时为 None。"""
    return os.fsdecode(os.fspath(path)) if isinstance(path, (str, bytes, os.PathLike)) else None


def _descriptor_itself(what: str, fd: int) -> None:
    """路径参数本身是描述符的操作（列举、截断、改权限、改时间）：目标是描述符所指的那一项，按 `_refuse_if_observed` 判。"""
    resolved = _descriptor_path(fd)
    _refuse_if_observed(what, resolved, "描述符查不出指向哪里" if resolved is None else f"描述符指向 {resolved}")


def _end(what: str, path: object, dir_fd: int | None) -> object:
    """一次操作的一端（给出的名字与它的目录描述符）在记录里按哪个路径算。没有给出目录描述符、或名字是绝对的（目录描述符这时不起作用），
    就是给出的名字，照普通的操作记。名字是相对的而给出了目录描述符时，目标是描述符所指的目录接上这个名字（名字里最后一级之前的符号链接
    照系统的做法解析，最后一级不跟随），按 `_refuse_if_observed` 判；落在别处时给出目标的绝对路径：它不在观察的目录之下，单独不记，
    改名与建链接的另一端在观察的目录之下时这一端写成它。"""
    name = _given_name(path)
    if dir_fd in (None, -1) or name is None or os.path.isabs(name):
        return path
    base = _descriptor_path(dir_fd)
    if base is None:
        _refuse_if_observed(what, None, "目录描述符查不出指向哪里")
        return path
    head, tail = os.path.split(name)
    if tail in ("", ".", ".."):
        target = os.path.realpath(os.path.join(base, name))
    else:
        target = os.path.join(os.path.realpath(os.path.join(base, head)), tail)
    _refuse_if_observed(what, target, f"目标是 {target}")
    return target


def _guarded_os_open(path, flags, mode=0o777, *, dir_fd=None):
    """有记录正在观察时替代 `os.open`。审计事件里没有 dir_fd：带 dir_fd、名字是相对的打开先按 `_end` 判，照常执行时这次打开的审计事件
    不再按当前目录解析那个名字；名字是绝对的（dir_fd 不起作用）照普通的打开记。"""
    name = _given_name(path)
    if dir_fd is None or getattr(_IN_HOOK, "active", False) or name is None or os.path.isabs(name):
        return _os_open_before(path, flags, mode, dir_fd=dir_fd)
    _IN_HOOK.active = True
    try:
        _end(f"打开 {name!r}", path, dir_fd)
        return _os_open_before(path, flags, mode, dir_fd=dir_fd)
    finally:
        _IN_HOOK.active = False


def _file_event(event: str, args: tuple) -> None:
    if event == "open":
        target, flags = args[0], args[2]
        if isinstance(target, int):
            return  # 按描述符包成文件对象（os.fdopen、open(fd)）不是一次新的打开
        directory = bool(flags & getattr(os, "O_DIRECTORY", 0))
        _record("opendir" if directory else "open", target, _flags_text(flags))
        return
    if event == "sqlite3.connect":
        target, detail = args[0], ""
        if isinstance(target, str) and target.startswith("file:"):
            parts = urlsplit(target)
            target, detail = unquote(parts.path), parts.query
        if isinstance(target, (str, bytes, os.PathLike)) and os.fsdecode(os.fspath(target)) != ":memory:":
            _record("sqlite", target, detail)
        return
    kind = event.removeprefix("os.")
    if event in ("os.scandir", "os.listdir"):
        target = "." if args[0] is None else args[0]
        if isinstance(target, int):
            _descriptor_itself(f"{event} 列举的目录", target)
            return
        _record(kind, target, "")
        return
    if event in ("os.rename", "os.link"):
        src, dst, src_dir_fd, dst_dir_fd = args
        src = _end(f"{event} 的原名 {_given_name(src)!r}", src, src_dir_fd)
        dst = _end(f"{event} 的新名 {_given_name(dst)!r}", dst, dst_dir_fd)
        if event == "os.rename":
            _record_pair(kind, src, dst)
        else:
            _record_pair(kind, dst, src)
        return
    if event == "os.symlink":
        target, link, dir_fd = args
        link = _end(f"os.symlink 新建的链接 {_given_name(link)!r}", link, dir_fd)
        _record(kind, link, os.fsdecode(os.fspath(target)))
        return
    path, dir_fd = args[0], (None if event == "os.truncate" else args[-1])
    if isinstance(path, int):
        _descriptor_itself(f"{event} 的对象", path)
        return
    path = _end(f"{event} {_given_name(path)!r}", path, dir_fd)
    if event in ("os.mkdir", "os.chmod"):
        detail = oct(args[1])
    elif event == "os.truncate":
        detail = str(args[1])
    elif event == "os.utime":
        times, ns = args[1], args[2]
        detail = "" if times is None and ns is None else (f"ns={ns}" if ns is not None else f"times={times}")
    else:
        detail = ""
    _record(kind, path, detail)


def _record(kind: str, target: object, detail: str) -> None:
    for rec in list(_FILE_RECORDERS):
        name = rec.name_of(target)
        if name is not None:
            rec.ops.append(FileOp(kind, name, detail))


def _record_pair(kind: str, path: object, other: object) -> None:
    for rec in list(_FILE_RECORDERS):
        name, other_name = rec.name_of(path), rec.name_of(other)
        if name is None and other_name is None:
            continue
        rec.ops.append(FileOp(kind, name if name is not None else os.path.abspath(os.fsdecode(os.fspath(path))),
                              other_name if other_name is not None else os.path.abspath(os.fsdecode(os.fspath(other)))))


@contextlib.contextmanager
def file_ops(root: str | os.PathLike):
    """在 with 块里记下 root 之下的每一次文件操作，按发生的先后（条目的种类与写法见 `FileOp`）；所有线程里的都算。经审计事件观察：C 扩展
    里的打开同样记到（SQLite 连接之后在它自己内部打开的日志与共享内存文件不记）；没有审计事件的操作不记，如 os.stat、os.path.exists、
    os.access 一类只读属性的调用；别的进程（子进程）里的操作看不到。root 本身在进入时解析一次，给出的路径与解析之后的路径都算。

    按描述符给出的操作按它的目标判断。名字相对于一个目录描述符时（带 dir_fd 的打开、改名、建链接、建符号链接、删除、建目录、删目录、
    改权限、改时间），目标是描述符所指的目录接上这个名字（最后一级之前的符号链接照系统的做法解析，最后一级不跟随）；路径参数本身是描述符
    时（列举、截断、改权限、改时间），目标是描述符所指的那一项。目标落在 root 之下、或描述符查不出指向哪里（这个平台查不出，或描述符
    已不可用）时：这次操作抛出 `DescriptorRelativeOperation`、不执行，用例在 with 块结束时失败（被观察的代码把这个异常吞掉也一样）；
    不按当前目录解析那个名字。目标在别处的照常执行、不记（shutil.rmtree 删别处的目录就是这样的操作；删 root 之下的目录时它按描述符
    列举，被拒绝）；改名与建链接的另一端在 root 之下时这一次照常记下，按描述符给出的那一端写成目标的绝对路径。名字是绝对路径时目录描述符
    不起作用，照普通的操作记。

    看不到、用例也不失败的两种落点（都因为路径按给出的名字认）：经 root 之外、指向 root 之下的符号链接按名字读、写、删 root 下的文件，
    名字在 root 之外，不记；用观察开始之前取走的 `os.open` 引用（如 `opener = os.open` 之后的 `opener(名字, …, dir_fd=…)`）做带 `dir_fd`
    的打开，它绕过观察期间换上的守卫，审计事件里没有目录描述符，名字按当前目录解析，不在 root 之下时不记。

    例：`with file_ops(reports) as ops: got = cli_exit([...])` …… `assert ops == [FileOp("opendir", ".", "O_RDONLY"),
    FileOp("scandir", "."), FileOp("open", "r1/run_meta.json", "O_RDONLY")]`
    """
    global _OS_OPEN_GUARD_USERS, _os_open_before
    _ensure_audit_hook()
    rec = _FileRecorder(root)
    with _AUDIT_LOCK:
        _FILE_RECORDERS.append(rec)
        if _OS_OPEN_GUARD_USERS == 0 and os.open is not _guarded_os_open:
            _os_open_before, os.open = os.open, _guarded_os_open
        _OS_OPEN_GUARD_USERS += 1
    try:
        yield rec.ops
    finally:
        with _AUDIT_LOCK:
            _FILE_RECORDERS.remove(rec)
            _OS_OPEN_GUARD_USERS -= 1
            if _OS_OPEN_GUARD_USERS == 0 and os.open is _guarded_os_open:   # 块里另被换掉的 os.open 留给换它的一方复原
                os.open = _os_open_before
    if rec.violations:
        import pytest

        pytest.fail("file_ops 观察期间出现按描述符给出的文件操作：\n" + "\n".join(f"- {v}" for v in rec.violations))


# ---- 起进程 ----

class Spawn(NamedTuple):
    """测试进程里的一次起进程，按审计事件给出的样子：途径、可执行文件、参数、工作目录、环境。

    - popen：`subprocess.Popen`（subprocess 的 run、call、check_output 都经它；`_inline_children` 起后台进程的线程替身同样记在这里）。
      工作目录没有给出时为 None。
    - posix_spawn（含 posix_spawnp）与 exec（os.exec* 一族）：可执行文件、参数与环境，工作目录为 None；subprocess 自己经 os.posix_spawn
      起进程时只记那一条 popen。
    - 这三种的环境没有给出时，记那一刻继承来的整份 `os.environ`。
    - system：参数是那一条命令，其余为 None。fork、forkpty：只记途径。"""
    via: str
    executable: str | None = None
    args: list[str] | None = None
    cwd: str | None = None
    env: dict[str, str] | None = None


class SpawnRefused(AssertionError):
    """`spawns(refuse=…)` 拒绝的一次起进程。"""


class _SpawnRecorder:
    def __init__(self, refuse: "str | Callable[[Spawn], str | None] | None") -> None:
        self.spawned: list[Spawn] = []
        self.refused: list[str] = []
        self.refuse = refuse

    def reason(self, spawn: Spawn) -> str | None:
        if self.refuse is None or isinstance(self.refuse, str):
            return self.refuse
        return self.refuse(spawn)


_SPAWN_RECORDERS: list[_SpawnRecorder] = []
_SPAWN_EVENTS = frozenset({"subprocess.Popen", "os.posix_spawn", "os.exec", "os.system", "os.fork", "os.forkpty"})


def _texts(values) -> list[str]:
    return [os.fsdecode(os.fspath(v)) if isinstance(v, (str, bytes, os.PathLike)) else str(v) for v in values]


def _environment(env) -> dict[str, str]:
    return {os.fsdecode(k): os.fsdecode(v) for k, v in (os.environ if env is None else env).items()}


def _spawn_event(event: str, args: tuple) -> None:
    if event == "os.posix_spawn":
        import subprocess as _subprocess

        caller = sys._getframe(2)   # 0 是这个函数，1 是 _audit；2 是调用 os.posix_spawn 的那一帧
        if caller.f_code is _subprocess.Popen._posix_spawn.__code__:
            return                  # subprocess.Popen 自己经 os.posix_spawn 起进程：已记作那一条 popen
    if event == "subprocess.Popen":
        executable, argv, cwd, env = args
        spawn = Spawn("popen", os.fsdecode(os.fspath(executable)), _texts(argv),
                      None if cwd is None else os.fsdecode(os.fspath(cwd)), _environment(env))
    elif event in ("os.posix_spawn", "os.exec"):
        path, argv, env = args
        spawn = Spawn(event.removeprefix("os."), os.fsdecode(os.fspath(path)), _texts(argv), None, _environment(env))
    elif event == "os.system":
        spawn = Spawn("system", None, [os.fsdecode(args[0])])
    else:
        spawn = Spawn(event.removeprefix("os."))
    refusals = []
    for rec in list(_SPAWN_RECORDERS):
        rec.spawned.append(spawn)
        reason = rec.reason(spawn)
        if reason is not None:
            rec.refused.append(f"{reason}（{spawn.via}：{spawn.args if spawn.args is not None else '没有参数'}）")
            refusals.append(reason)
    if refusals:
        raise SpawnRefused("；".join(refusals))


@contextlib.contextmanager
def spawns(*, refuse: "str | Callable[[Spawn], str | None] | None" = None):
    """在 with 块里记下测试进程起的每一个进程，按先后（条目的写法见 `Spawn`）；所有线程里的都算，经审计事件观察。子进程自己再起的进程
    看不到。

    `refuse` 给出时拒绝起进程：是一句说明时拒绝每一次，是函数时对每一次调用 `refuse(spawn)`，返回一句说明即拒绝、返回 None 照常起。被
    拒绝的那一次照样记进列表，随即抛出 `SpawnRefused`、进程不起；用例在 with 块结束时失败（被观察的代码把这个异常吞掉也一样）。
    「这条用例不许起子进程」的守卫都用它。

    例：`with spawns() as spawned: cli_exit([...])` …… `assert spawned == [Spawn("popen", sys.executable, [sys.executable, "-m", …],
    None, {…})]`；
    `with spawns(refuse="装配期间不应启动子进程"): …`
    """
    _ensure_audit_hook()
    rec = _SpawnRecorder(refuse)
    with _AUDIT_LOCK:
        _SPAWN_RECORDERS.append(rec)
    try:
        yield rec.spawned
    finally:
        with _AUDIT_LOCK:
            _SPAWN_RECORDERS.remove(rec)
    if rec.refused:
        import pytest

        pytest.fail("spawns 拒绝了起进程：\n" + "\n".join(f"- {r}" for r in rec.refused))


# ---- 目录快照 ----

@dataclass(frozen=True)
class File:
    """快照里的一个普通文件：全部字节；`tree(..., stat=True)` 时另带权限位与修改时刻（纳秒），否则这两项为 None。"""
    data: bytes
    mode: int | None = None
    mtime_ns: int | None = None


@dataclass(frozen=True)
class Dir:
    """快照里的一个目录；`stat=True` 时另带权限位与修改时刻。"""
    mode: int | None = None
    mtime_ns: int | None = None


@dataclass(frozen=True)
class Link:
    """快照里的一个符号链接：链接的目标（原样，不跟随）；`stat=True` 时另带链接本身的权限位与修改时刻。"""
    target: str
    mode: int | None = None
    mtime_ns: int | None = None


@dataclass(frozen=True)
class Other:
    """快照里的别的种类（fifo、socket、char device、block device）：只记种类，不读内容；`stat=True` 时另带权限位与修改时刻。"""
    kind: str
    mode: int | None = None
    mtime_ns: int | None = None


_OTHER_KINDS = ((stat_module.S_ISFIFO, "fifo"), (stat_module.S_ISSOCK, "socket"), (stat_module.S_ISCHR, "char device"),
                (stat_module.S_ISBLK, "block device"))


def _snapshot_entry(path: str, st: os.stat_result, with_stat: bool) -> "File | Dir | Link | Other":
    extra = (stat_module.S_IMODE(st.st_mode), st.st_mtime_ns) if with_stat else (None, None)
    if stat_module.S_ISLNK(st.st_mode):
        return Link(os.readlink(path), *extra)
    if stat_module.S_ISDIR(st.st_mode):
        return Dir(*extra)
    if stat_module.S_ISREG(st.st_mode):
        with open(path, "rb") as f:
            return File(f.read(), *extra)
    return Other(next((name for test, name in _OTHER_KINDS if test(st.st_mode)), "unknown"), *extra)


def tree(root: str | os.PathLike, *, stat: bool = False) -> "dict[str, File | Dir | Link | Other]":
    """root 之下的整份快照：键是相对 root 的路径（POSIX 写法，root 自身是 "."），按键排序；全部层级；不跟随符号链接；条目带类型（`File`
    带全部字节、`Dir`、`Link` 带目标、`Other` 只记种类）；以点开头的名字照列，不内置任何过滤（要去掉的由用例明确去掉）。root 不在、
    或某个子目录列不出（没有权限）时抛出 OSError，不跳过。`stat=True` 时每项另带权限位与修改时刻，核「没有被碰过」用它。快照自己的读取
    不进 `file_ops` 的记录。

    要把一个文件与写出的文字相比时取它的字节、按 UTF-8 严格解码（`tree(d)["r1/reconcile.log"].data.decode("utf-8")`，或
    `path.read_bytes().decode("utf-8")`）：`read_text` 会转换换行，照不出写下的 \\r\\n。

    例：`assert tree(reports / run_id) == {".": Dir(), "run_meta.json": File(b'{...}'), "jobs": Dir(), …}`
    """
    out: dict[str, File | Dir | Link | Other] = {}

    def visit(rel: str, full: str) -> None:
        entry = _snapshot_entry(full, os.lstat(full), stat)
        out[rel] = entry
        if isinstance(entry, Dir):
            with os.scandir(full) as entries:
                names = sorted(e.name for e in entries)
            for name in names:
                visit(name if rel == "." else f"{rel}/{name}", os.path.join(full, name))

    with _helper_own_operations():
        visit(".", os.fspath(root))
    return dict(sorted(out.items()))


# ── 表格与树 ──────────────────────────────────────────────────────────────────

class Table(NamedTuple):
    """一张表的内容：表头各格与每一行的各格，都是格里的文字。"""
    header: list[str]
    rows: list[list[str]]


class Tree(NamedTuple):
    """一棵树的内容：先序排列的节点，每个是 (层级, 标签文字)，根是第 0 层。"""
    nodes: list[tuple[int, str]]


_ANSI = re.compile(r"\x1b\[")


class _Frames(NamedTuple):
    """表格框线与树引导线的一种写法。`textui` 在写得出圆角框线的输出流上用圆角框线与线条字符的引导线，写不出时改用 ASCII 字符（ADR 0047
    「渲染面单点」条），表格与树各自判断。表格的三条横线各写成 (左端, 竖线处, 右端)，竖线处为 None 的横线（ASCII 的上框与下框）只在
    两端有字符，竖线的位置取自表头下的分隔线；`horizontal` 是横线，`bar` 是行里的竖线。树的 `guides` 是节点下方的竖线与空白，
    `branches` 引出一个节点，各占 4 格。"""
    top: tuple[str, str | None, str]
    head: tuple[str, str, str]
    bottom: tuple[str, str | None, str]
    horizontal: str
    bar: str
    guides: tuple[str, str]
    branches: tuple[str, str]


_ROUNDED = _Frames(("╭", "┬", "╮"), ("├", "┼", "┤"), ("╰", "┴", "╯"), "─", "│", ("│   ", "    "), ("├── ", "└── "))
_ASCII = _Frames(("+", None, "+"), ("|", "+", "|"), ("+", None, "+"), "-", "|", ("|   ", "    "), ("+-- ", "`-- "))
_ALL_BRANCHES = _ROUNDED.branches + _ASCII.branches
_TREE_PREFIXES = tuple(dict.fromkeys(_ROUNDED.guides + _ASCII.guides + _ALL_BRANCHES))   # 树里除根以外的每一行以其中之一开头
_ASCII_BORDER = re.compile(r"\+-+\+")   # ASCII 表格的上框与下框（两者相同）


def _check_plain(text: str) -> None:
    if _ANSI.search(text):
        raise ValueError("输出里有 ANSI 转义序列：解析之前先关掉颜色（测试夹具固定关色）")


def _cell_size(ch: str) -> int:
    from rich.cells import get_character_cell_size

    return get_character_cell_size(ch)


def _columns_of(border: str, ends: tuple[str, str | None, str], horizontal: str) -> list[int]:
    """一条横线（上框、表头下的分隔线、下框）里竖线所在的位置（按格计）：`ends` 是这条横线的 (左端, 竖线处, 右端)，竖线处为 None 时只有
    两端。框线字符都占一格。"""
    left, mid, right = ends
    inner = {horizontal} if mid is None else {horizontal, mid}
    if len(border) < 2 or not (border.startswith(left) and border.endswith(right)) or set(border[1:-1]) - inner:
        raise ValueError(f"不是表格的框线：{border!r}")
    return [i for i, ch in enumerate(border) if ch in (left, mid, right)]


def _split_row_line(line: str, columns: list[int], bar: str) -> list[str]:
    """表格的一行文字按竖线的位置（按格计）切成各格，去掉每格两侧各一格的留白与行尾的补白。竖线 `bar` 不在框线对应的位置即抛出
    ValueError；格里的文字本身含竖线时，它不在那些位置上，照样是格里的文字。"""
    cells: list[str] = []
    pos, current = 0, ""
    expect = iter(columns)
    border = next(expect)
    for ch in line:
        if pos == border:
            if ch != bar:
                raise ValueError(f"第 {pos} 格应是竖线：{line!r}")
            if pos != columns[0]:
                if not (current.startswith(" ") and current.endswith(" ")):
                    raise ValueError(f"格的两侧缺留白：{line!r}")
                cells.append(current[1:].rstrip(" "))
            current = ""
            border = next(expect, -1)
        elif pos > border >= 0:
            raise ValueError(f"一个宽字符跨过了竖线：{line!r}")
        else:
            current += ch
        pos += _cell_size(ch)
    if border != -1 or current:
        raise ValueError(f"行的宽度与框线不同：{line!r}")
    return cells


def _fold_separator(before: str, after: str, width: int) -> str:
    """一格里折行处原本是什么：按 rich 的折行规则（先在空白处换行，一个词比列宽还长才在词中折断）推回。`before` 是折行处之前那一行
    （已去掉行尾空白），`after` 是之后那一行，`width` 是这一列能放文字的宽度。"""
    from rich.cells import cell_len

    if not after:
        return "\n"
    if not re.search(r"\s", before) and cell_len(before) + _cell_size(after[0]) > width:
        return ""                                           # 一个长词在列宽处折断
    first_word = re.match(r"\S*", after).group(0)
    if cell_len(before) + 1 + cell_len(first_word) > width:
        return " "                                          # 在空白处换行：下一个词接在空格之后放不下
    return "\n"                                             # 放得下而另起一行：格里原有的换行


def _refold(text: str, width: int) -> list[str]:
    """一段文字放进能放 width 格文字的列里、按 textui 折行列的设置（rich 的 fold）折成的各行，去掉行尾空白。"""
    import io

    from rich.console import Console
    from rich.text import Text

    console = Console(file=io.StringIO(), width=max(width, 1), color_system=None, highlight=False, markup=False, emoji=False)
    return [line.plain.rstrip(" ") for line in Text(text).wrap(console, width, overflow="fold")]


class FoldedCell(str):
    """折过行的列里的一格。字符串的值是按 `_fold_separator` 推回的一种读法；与一个字符串比较时，那个字符串放进同样宽的列里折出同样的
    各行即算相等：渲染之后看不出差别的几种写法（词恰好占满一行而后接空格，与没有空格的长词折断；原有的换行恰在折行也会断开的位置，与
    那里的空格）都与它相等，看得出差别的不等。"""

    fragments: tuple[str, ...]
    width: int

    def __new__(cls, fragments: list[str], width: int) -> "FoldedCell":
        text = fragments[0]
        for before, after in zip(fragments, fragments[1:]):
            text += _fold_separator(before, after, width) + after
        if _refold(text, width) != fragments:
            raise ValueError(f"折行的格推不回原文：{fragments!r}")
        cell = super().__new__(cls, text)
        cell.fragments, cell.width = tuple(fragments), width
        return cell

    def __eq__(self, other: object) -> bool:
        if isinstance(other, FoldedCell):
            return (self.fragments, self.width) == (other.fragments, other.width)
        if isinstance(other, str):
            return tuple(_refold(other, self.width)) == self.fragments
        return NotImplemented

    def __ne__(self, other: object) -> bool:
        equal = self.__eq__(other)
        return equal if equal is NotImplemented else not equal

    __hash__ = str.__hash__


def _merge_cell(fragments: list[str], width: int, folded: bool, padded_above: bool) -> str:
    """一格在一组行里的各个片段合回格里的文字。同一行别的格更高时，这一格在补白一侧的空片段是补白：`padded_above` 为真（表头，渲染
    把它底端对齐）时补白在上方，否则（数据行，顶端对齐）在下方；另一侧的空片段是格里的空行。"""
    if padded_above:
        while len(fragments) > 1 and fragments[0] == "":
            fragments = fragments[1:]
    else:
        while len(fragments) > 1 and fragments[-1] == "":
            fragments = fragments[:-1]
    if not fragments:
        return ""
    if not folded:
        return "\n".join(fragments)
    return FoldedCell(fragments, width)


def _table_frames(top: str) -> _Frames:
    """一张表的框线是哪种写法，按上框的第一个字符认：「╭」是圆角框线，「+」是 ASCII 框线；都不是时抛出 ValueError。"""
    for frames in (_ROUNDED, _ASCII):
        if top.startswith(frames.top[0]):
            return frames
    raise ValueError(f"不是表格的框线：{top!r}")


def _table_from_lines(lines: list[str], folded: Sequence[int]) -> Table:
    """一张表的各行（上框到下框）解析成 `Table`。框线按上框认出写法，之后的分隔线、下框与各行的竖线都须是同一种：混用时对不上，抛出
    ValueError。"""
    if len(lines) < 3:
        raise ValueError(f"不是表格：{lines!r}")
    frames = _table_frames(lines[0])
    top = _columns_of(lines[0], frames.top, frames.horizontal)
    sep = next((i for i, ln in enumerate(lines) if ln.startswith(frames.head[0] + frames.horizontal)), None)
    if sep is None:
        raise ValueError("表格没有表头下的分隔线")
    columns = _columns_of(lines[sep], frames.head, frames.horizontal)
    edges = columns if frames.top[1] is not None else [columns[0], columns[-1]]   # 只在两端有字符的上下框
    if top != edges or _columns_of(lines[-1], frames.bottom, frames.horizontal) != edges:
        raise ValueError("表格的几条框线不对齐")
    widths = [right - left - 3 for left, right in zip(columns, columns[1:])]  # 去掉竖线自己与两侧各一格的留白

    def merge(group: list[list[str]], *, in_header: bool, ambiguous: str) -> list[str]:
        # 补白所在的那一头（表头在上、数据行在下）各格全空：渲染出来看得见，却分不出属于哪一格；当作补白略去，它就从解析结果里消失，
        # 所以以 ambiguous 抛出（见 parse_table）。另一头各格全空是各格的内容，照常合回。
        if len(group) > 1 and not any(group[0] if in_header else group[-1]):
            raise ValueError(ambiguous)
        return [_merge_cell([cells[i] for cells in group], widths[i], i in folded, in_header) for i in range(len(widths))]

    header = merge([_split_row_line(ln, columns, frames.bar) for ln in lines[1:sep]], in_header=True,
                   ambiguous="表格的表头里，文字之上有一行各格全空：分不出是哪一格的文字以换行开头，读不成确定的值")
    rows: list[list[list[str]]] = []
    for ln in lines[sep + 1:-1]:
        cells = _split_row_line(ln, columns, frames.bar)
        if cells[0]:
            rows.append([cells])
        elif rows:
            rows[-1].append(cells)                          # 第一格空着：上一行的格在这里折到了下一行
        else:
            raise ValueError(f"表格的第一行第一格是空的：{ln!r}")
    return Table(header, [merge(group, in_header=False, ambiguous=f"表格的第 {n} 行（第一格是 {group[0][0]!r}）之下有一行各格全空："
                                "分不出是哪一格的文字以换行结尾，读不成确定的值") for n, group in enumerate(rows, 1)])


def _text_lines(text: str, end: str, what: str, *, blank_last_line: bool) -> list[str]:
    """`parse_output`、`parse_table`、`parse_tree` 按 `end` 认文本的末尾，再按 \\n 切成行（规则与 `json_doc` 的 `end` 同一口径）：
    `end="\\n"` 时文本恰以一个换行结尾（空文本除外），`end=""` 时文本末尾没有换行；去掉 end 之后末尾还有换行的，只有 blank_last_line
    为真（人读输出的最后一行是空行）且 end 是换行时才是一行空行，别的情形抛出 ValueError。end 只能是这两种。"""
    if end not in ("\n", ""):
        raise ValueError(f"end 只能是 '\\n' 或 ''，给出的是 {end!r}")
    if not text:
        return []
    if end and not text.endswith(end):
        raise ValueError(f"{what}的末行没有以换行结尾：{text[-200:]!r}")
    body = text[:len(text) - len(end)]
    if body.endswith("\n") and not end:
        raise ValueError(f"{what}的末尾有换行（给了 end=\"\"，末尾不应有换行）：{text[-200:]!r}")
    if body.endswith("\n") and not blank_last_line:
        raise ValueError(f"{what}的末尾多了一个换行：{text[-200:]!r}")
    return body.split("\n")


def parse_table(text: str, *, folded: Sequence[int] = (), end: str = "\n") -> Table:
    """把 `textui.render_table` 渲染出的一张表解析成 `Table(表头各格, 各行各格)`：只取格里的文字，不看空格数与框线。两种框线都认：写得出
    圆角框线的输出流上的圆角框线，与写不出时的 ASCII 框线（上下框只在两端有「+」，竖线的位置取自表头下的分隔线）；同一份数据在两种
    输出流上渲染，格里的文字两种输出流都写得出时解析出的 `Table` 相同（写不出的字符在那个输出流上是转义，解析出的是转义之后的文字）。
    一张表里两种框线混用时抛出 ValueError。

    一格占几行时合回一格：不在 `folded` 里的列，各行之间以换行连接（格里的文字本身带换行；标准输出不是终端时表不折行，测试里渲染的
    表都是这样）。`folded` 列出按终端宽度在格内折过行的列（render_table 的 wrap 里、且这张表确实比它不折行时窄），这些列的格是
    `FoldedCell`：长词在列宽处折断的接回，在空白处换的行补回一个空格，放得下而另起的行是原有的换行；与期望的字符串比较时，期望放进
    同样宽的列里折出同样的各行即算相等（折行之后渲染相同的几种写法从输出里分不出来，见 FoldedCell）。

    一格比同一行别的格矮时，补白在哪一头随渲染：渲染把表头底端对齐、数据行顶端对齐。两种行按同一条规则读，只是两头对调：
    - 补白那一头（表头在上方，数据行在下方）：一格在这一头的空片段是补白，不进格里的文字。这一头的那一行各格全空时，分不出它属于哪一格
      的文字，抛出 ValueError，不当作补白略去（略去会让渲染出来看得见的空行从解析结果里消失）：表头的第一行各格全空时分不出是哪一格的
      文字以换行开头，数据行的最后一条续行各格全空时分不出是哪一格的文字以换行结尾（被测代码让某一格以换行结尾时就是这样）。
    - 另一头（表头在下方，数据行在上方）：空片段是格里的空行，这一头的那一行各格全空时是各格的内容，表头的最后一行各格全空读成各格末尾
      的换行。数据行的第一行第一格不空（见下「前提」），这一头不会全空：各格都以换行开头的数据行，渲染出来与上一行各格以换行结尾相同，
      按上一行的规则抛出（它是第一行时，按第一格空着的首行抛出）。
    - 夹在有字的行之间、各格全空的一行，是有字的那几格里的空行。
    渲染出来相同的几种文字读成补白一侧不带换行的那一种：同一行有更高的格时，数据行里的 "a" 与 "a\\n"、表头里的 "a" 与 "\\na" 渲染相同，
    读成 "a"，整格没有字的格与只含换行的格渲染相同，读成 ""。

    前提：每一行的第一格只占一行且不空（各渲染点的第一列都是不折行的标识列），第一格空着的一行是上一行的格折下来的。表格之外不能有
    别的行。末尾按 `end` 认：缺省的 `"\\n"` 要文本恰以一个换行结尾（命令打出的表），给 `""` 时文本末尾不得有换行（`render_table`
    直接返回的文字），末尾多一个或少一个换行都抛出 ValueError，同 `json_doc` 的 `end`。不是这个形态的文字抛出 ValueError。

    例：`assert parse_table(render_table(["a", "b"], [["x", None]]), end="") == Table(["a", "b"], [["x", "-"]])`
    """
    _check_plain(text)
    return _table_from_lines(_text_lines(text, end, "表格", blank_last_line=False), folded)


def _tree_frames(lines: list[str]) -> _Frames:
    """一棵树用的是哪种引导线：根之后第一个引出节点的行所用的那一种（只有根时两种都一样）。"""
    for line in lines[1:]:
        for frames in (_ROUNDED, _ASCII):
            pos = 0
            while line.startswith(frames.guides, pos):
                pos += 4
            if line.startswith(frames.branches, pos):
                return frames
    return _ROUNDED


def _tree_from_lines(lines: list[str]) -> Tree:
    """一棵树的各行解析成 `Tree`。引导线按第一个引出节点的行认出写法，之后各行的引导线与分支都按这一种读：另一种写法出现在上一个节点的
    标签起点之前（引导线所在的那几格）时，那一行既不引出节点、也不是标签的续行，抛出 ValueError；从标签起点开始的文字是那个标签的续行，
    不论它以什么开头（渲染出的多行标签就是这样，两者分不开）。"""
    if not lines or lines[0].startswith(_TREE_PREFIXES):
        raise ValueError(f"不是一棵树：{lines[:3]!r}")
    frames = _tree_frames(lines)
    nodes: list[list] = [[0, lines[0]]]
    for line in lines[1:]:
        pos = 0
        while line.startswith(frames.guides, pos):
            pos += 4
        depth = nodes[-1][0]
        if line.startswith(frames.branches, pos):
            if pos // 4 + 1 > depth + 1:
                raise ValueError(f"节点比上一个节点深了不止一层：{line!r}")
            nodes.append([pos // 4 + 1, line[pos + 4:]])
        elif all(line[4 * k:4 * k + 4] in frames.guides for k in range(depth)):
            nodes[-1][1] += "\n" + line[4 * depth:]       # 多行标签的续行：对齐到标签起点
        else:
            raise ValueError(f"不是树的一行：{line!r}")
    return Tree([(depth, label) for depth, label in nodes])


def parse_tree(text: str, *, end: str = "\n") -> Tree:
    """把 `textui.render_tree` 渲染出的一棵树解析成 `Tree([(层级, 标签), …])`（先序、根为第 0 层）：只取层级与标签的文字，不看引导线。
    两种引导线都认：写得出线条字符的输出流上的「├── 」「└── 」「│   」，与写不出时的 ASCII 字符「+-- 」「`-- 」「|   」；同一棵树在两种
    输出流上渲染，标签的文字两种输出流都写得出、续行不以分支开头时，解析出的 `Tree` 相同（续行以那个输出流的分支开头时与子节点分不开、
    读成子节点，见模块头）。引导线的写法按第一个引出节点的行认：另一种写法出现在上一个节点的标签起点之前时抛出 ValueError，从标签起点
    开始的文字是那个标签的续行。多行标签的续行合回一个节点、以换行连接。末尾按 `end` 认，同 `parse_table`：缺省要恰以一个换行结尾，
    给 `""` 时（`render_tree` 直接返回的文字）末尾不得有换行。不是这个形态的文字抛出 ValueError。

    例：`assert parse_tree(out) == Tree([(0, "run r1"), (1, "job a"), (2, "scenario 1")])`
    """
    _check_plain(text)
    return _tree_from_lines(_text_lines(text, end, "树", blank_last_line=False))


def _table_bottom(line: str) -> Callable[[str], object] | None:
    """`parse_output` 里一行是不是一张表的上框：是时给出认这张表下框的判定（圆角框线是以「╰」开头的一行，ASCII 框线是与上框同样只在
    两端有「+」的一行），不是时为 None。"""
    if line.startswith(_ROUNDED.top[0]):
        return lambda candidate: candidate.startswith(_ROUNDED.bottom[0])
    if _ASCII_BORDER.fullmatch(line):
        return _ASCII_BORDER.fullmatch
    return None


def parse_output(text: str, *, end: str = "\n") -> list[str | Table | Tree]:
    """把一段人读输出（命令的整个标准输出）逐段解析：表格成 `Table`，树成 `Tree`，其余每一行原样成一个字符串（空行是 ""）。整段输出的
    每一行都落在结果里，用例与写出的期望整份相等。

    认法：以「╭」开头的一行到下一个以「╰」开头的行是一张圆角框线的表，只由「+」与「-」组成、两端是「+」的一行到下一个这样的行是一张
    ASCII 框线的表（都按 parse_table，不折行）；下一行以分支（「├── 」「└── 」「+-- 」「`-- 」）开头的一行是树根，之后以引导线或分支
    开头的行都属于这棵树（按 parse_tree，两种引导线混用时怎样读见它）。所以没有子节点的树就是一行文字，根的标签只能有一行。表格与树
    各自认写法：同一段输出里一张表用 ASCII 框线、一棵树用线条字符（写不出圆角、写得出线条字符的输出流上 textui 就这样渲染）照常解析。
    末尾按 `end` 认，同 `json_doc` 的 `end`：缺省的 `"\\n"` 要输出以换行结尾（空输出除外；换行之前还有一个换行时，最后一行是空行），
    给 `""` 时（渲染函数直接返回、末尾不带换行的文字）末尾不得有换行；不合时抛出 ValueError。

    例：`assert parse_output(cap.out) == ["本机各引擎能否使用……：", Table(["引擎", "状态", …], [[…], […]])]`；
    `parse_output(render_text(result), end="")`
    """
    _check_plain(text)
    lines = _text_lines(text, end, "输出", blank_last_line=True)
    blocks: list[str | Table | Tree] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        bottom = _table_bottom(line)
        if bottom is not None:
            last = next((j for j in range(i + 1, len(lines)) if bottom(lines[j])), None)
            if last is None:
                raise ValueError(f"表格没有下框：{line!r}")
            blocks.append(_table_from_lines(lines[i:last + 1], ()))
            i = last + 1
        elif i + 1 < len(lines) and lines[i + 1].startswith(_ALL_BRANCHES):
            after = i + 1
            while after < len(lines) and lines[after].startswith(_TREE_PREFIXES):
                after += 1
            blocks.append(_tree_from_lines(lines[i:after]))
            i = after
        else:
            blocks.append(line)
            i += 1
    return blocks
