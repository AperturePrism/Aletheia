// Command alethd 是 Aletheia 的核心服务进程。
//
// 对应 06 §3.1：
//
//	alethd 守护进程 —— 核心服务，承载全部业务逻辑与 API。
//	必须做：会话生命周期管理、状态持久化、任务执行、全部模块调度。
//	不做：不做任何 UI 渲染。
//	关键约束：默认仅监听 127.0.0.1（对 D19 的回应：安全默认）。
//
// 本文件在 I0 实现的是**启动顺序的骨架**。启动顺序不是实现细节，
// 而是安全边界（08 §1.1 硬约束 2）：
//
//	校验发生在最早时机 —— 在绑定端口、加载模型、初始化沙箱之前。
//	不留"先跑起来再校验"的窗口。
//
// 因此 main() 里的步骤顺序受 08 §1.1 保护，不得为了"先看到服务起来"
// 而调整。
package main

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/AperturePrism/aleth/core/aperture"
	"github.com/AperturePrism/aleth/core/api/server"
	"github.com/AperturePrism/aleth/core/checkpoint"
	"github.com/AperturePrism/aleth/core/config"
	"github.com/AperturePrism/aleth/core/focalplane"
	"github.com/AperturePrism/aleth/core/gateway"
	"github.com/AperturePrism/aleth/core/governor"
	"github.com/AperturePrism/aleth/core/ingest"
	"github.com/AperturePrism/aleth/core/ingest/httpx"
	"github.com/AperturePrism/aleth/core/ingest/nmap"
	"github.com/AperturePrism/aleth/core/ingest/nuclei"
	"github.com/AperturePrism/aleth/core/log"
	"github.com/AperturePrism/aleth/core/orchestrate"
	"github.com/AperturePrism/aleth/core/prism"
	"github.com/AperturePrism/aleth/core/scopekernel"
	"github.com/spf13/cobra"
	"go.uber.org/zap"

	"google.golang.org/grpc"
	"google.golang.org/grpc/health"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"
	"google.golang.org/grpc/reflection"
)

// exitOK 等退出码约定（08 §1.3）。
//
// 3 = 授权校验失败，4 = 范围越界熔断。这两个码是给 CI 与监控识别的，
// 不能和普通错误混在一起。
const (
	exitOK             = 0
	exitRuntimeError   = 1
	exitConfigError    = 2
	exitAuthFailed     = 3
	exitScopeViolation = 4
)

// grpcWebPathPrefix 是 gRPC-Web 桥接在 HTTP 端口上的挂载前缀。
//
// 必须与 web/src/lib/api.ts 的 GRPC_ENDPOINT（ws://<host>/grpc）
// 逐字符一致 —— 两侧不一致会让前端所有 RPC 表现为
// "Transport error: Failed to fetch"，而 WebUI 恰恰是本项目主界面
// （06 §3.3）。改动此处时同步改 api.ts，反之亦然。
const grpcWebPathPrefix = "/grpc/"

func main() {
	if err := rootCmd().Execute(); err != nil {
		// cobra 已打印错误。这里只负责把退出码映射到 08 §1.3 的约定。
		os.Exit(exitCodeFor(err))
	}
}

func rootCmd() *cobra.Command {
	cmd := &cobra.Command{
		Use:   "alethd",
		Short: "Aletheia 守护进程 —— 核心服务，承载全部业务逻辑与 API",
		Long: `alethd 是 Aletheia 的核心服务进程。

它以自托管方式运行，对外暴露 gRPC API（Protobuf over gRPC）与 WebUI 静态资源，
不渲染任何界面（见 docs/06 §3.1）。

启动前置条件（不可协商，见 docs/08 §1.1）：
  --authorization <roe.yaml>   必须提供授权凭证。
                               缺失 → 拒绝启动（退出码 3），不是警告。

安全默认（见 docs/02 §11.3 / docs/06 §5.1）：
  · 默认仅监听 127.0.0.1
  · Privacy Gateway 默认强制开启（不得通过 UI 关闭）
  · 零遥测默认

载体职责边界（docs/06 §3）：
  交互式渗透会话的主界面是 WebUI，不是 CLI。
  CLI（aleth）是控制平面：启动停止、脚本化、CI 集成、状态查询。`,
		SilenceUsage:  true, // 运行期错误不打印 usage（噪音且误导）
		SilenceErrors: false,
		RunE:          runDaemon,
	}

	// 全局 flag：配置文件路径。
	cmd.PersistentFlags().StringP("config", "c", "", "配置文件路径（YAML）。为空则只用默认值 + 环境变量。")

	// 授权凭证。这是 08 §1 的 Authorization Anchor。
	//
	// 为什么是必填而非默认值：无授权凭证不启动（08 §1.1 硬约束 1）。
	// 给默认值会让"忘了提供凭证"变成"启动成功但用了空 scope"。
	cmd.Flags().String("authorization", "",
		"授权凭证文件路径（roe.yaml，schema 见 docs/schemas/roe.schema.json）。必填。")

	return cmd
}

func runDaemon(cmd *cobra.Command, _ []string) error {
	cfgPath, _ := cmd.Flags().GetString("config")
	authPath, _ := cmd.Flags().GetString("authorization")

	// ---- 第 1 步：加载配置 ------------------------------------------------
	cfg, err := config.Load(cfgPath)
	if err != nil {
		// 配置错误：退出码 2（08 §1.3）。此时还不能用 log 包（logger 尚未构造），
		// 所以写 stderr。
		fmt.Fprintf(os.Stderr, "alethd: config error: %v\n", err)
		return errConfig{err: err}
	}

	// ---- 第 2 步：Authorization Anchor ------------------------------------
	//
	// 08 §1.1：校验发生在最早时机，在绑定端口、加载模型、初始化沙箱之前。
	// 校验内容是：凭证存在、结构合法、在有效期内、完整（必填字段齐全
	// + 至少一个 include 目标）。
	//
	// I0 只做"存在性与可读性"检查，完整校验在 I3 落地（见 04 §I3 交付物
	// 「Authorization Anchor（授权凭证校验）」）。
	// 但"无凭证不启动"这条在 I0 就必须成立 —— 它是 08 的硬约束，不是 I3 的可选项。
	if authPath == "" {
		msg := "Authorization Anchor: 拒绝启动 —— 未提供授权凭证。\n" +
			"  依据 docs/08 §1.1：无凭证不启动，不是警告、不是降级、不是「仅侦察模式」。\n" +
			"  用法：alethd --authorization roe.yaml\n" +
			"  凭证格式见 docs/08 §2，JSON Schema 见 docs/schemas/roe.schema.json。\n" +
			"  未授权扫描/渗透第三方系统是违法行为（docs/08 §8.2）。"
		fmt.Fprintf(os.Stderr, "alethd: %s\n", msg)
		return errAuth{err: errors.New("authorization credential is required")}
	}

	if err := requireReadableFile(authPath); err != nil {
		fmt.Fprintf(os.Stderr, "alethd: Authorization Anchor: 拒绝启动 —— %v\n", err)
		return errAuth{err: err}
	}
	cfg.Authorization.RoePath = authPath

	// ---- 第 3 步：存储路径与目录 ------------------------------------------
	cfg.DefaultFilePaths()
	if err := cfg.ResolvePaths(); err != nil {
		fmt.Fprintf(os.Stderr, "alethd: config error: %v\n", err)
		return errConfig{err: err}
	}

	// ---- 第 4 步：日志 -----------------------------------------------------
	//
	// 日志必须在 Auth 校验之后才构造（否则校验失败的输出会先落一份日志文件，
	// 而 08 §6.2 要求日志内容可审计、无敏感值 —— 越晚构造日志越好）。
	logger, err := log.New(log.Options{
		Level:  cfg.Logging.Level,
		Format: cfg.Logging.Format,
		File:   cfg.Logging.File,
	})
	if err != nil {
		fmt.Fprintf(os.Stderr, "alethd: cannot init logger: %v\n", err)
		return errRuntime{err: err}
	}
	defer func() { _ = logger.Sync() }()
	log.SetGlobal(logger)

	// ---- 第 5 步：确认配置自洽 --------------------------------------------
	if err := cfg.Validate(); err != nil {
		// P-4：失败即熔断，不降级。配置不自洽就拒绝启动，不"警告后继续"。
		logger.Error("config validation failed; refusing to start",
			zapErr(err))
		return errConfig{err: err}
	}

	// R7：Privacy Gateway 被显式关闭时的告警。
	//
	// 只能通过配置文件显式禁用；禁用时启动日志必须高亮告警（modules/M6 §4.2）。
	// 本项目不提供 UI 开关（09 §R7），因此除了改配置文件没有别的关闭路径。
	gatewayEnabled := cfg.PrivacyGatewayEnabled()
	if !gatewayEnabled {
		logger.Warn("⚠ Privacy Gateway DISABLED via config file: " +
			"real sensitive values may reach the model provider. " +
			"Default is ENABLED (docs/09 R7). This event is written to the audit log.")
	}

	logger.Info("alethd starting",
		zap.String("deploy_mode", string(cfg.Deploy)),
		zap.String("listen", cfg.ListenAddr()),
		zap.Bool("loopback_only", cfg.IsLoopback()),
		zap.Bool("privacy_gateway", gatewayEnabled),
		zap.Bool("telemetry", cfg.Telemetry.Enabled),
		zap.String("data_dir", cfg.Storage.DataDir),
		zap.String("authorization_path", filepath.Base(cfg.Authorization.RoePath)),
	)

	// ---- 第 6 步：基础设施 -------------------------------------------------
	// checkpoint 存储在 I0 只验证"可创建"（T6.3：检查点存储基础设施）。
	// 真实使用方（M5 的 rewind/fork）在 I6 接线。
	if _, err := checkpoint.NewStore(filepath.Join(cfg.Storage.DataDir, "checkpoints")); err != nil {
		logger.Error("cannot init checkpoint store", zapErr(err))
		return errRuntime{err: err}
	}

	// 原始工具输出的内容寻址存储（05 §2.1 RawOutputRef）。
	// 失败即拒绝启动（fail-closed）：证据存不进去的摄入层不能上线。
	rawStore, err := ingest.NewRawStore(cfg.Storage.EvidenceDir)
	if err != nil {
		logger.Error("cannot init evidence store", zapErr(err))
		return errRuntime{err: err}
	}

	// ---- 第 7 步：gRPC 服务 ------------------------------------------------
	//
	// I0 只装配"空实现"（05 的服务接口全部存在，能力均为 UNIMPLEMENTED）。
	// 真实能力在后续迭代逐个替换（见 04 §4）。
	registry := server.NewRegistry()

	// I1（04 §4）：IngestService 的 unimplementedIngest 在此替换为真实实现。
	// Scope / Gateway / Sandbox 三个执行前置依赖在 I3 交付 —— 未装配期间
	// Execute 显式返回 UPSTREAM_UNAVAILABLE（fail-closed，绝不绕过校验执行），
	// ListAdapters / ValidateTool 已可用。
	ingestCatalog, err := ingest.NewCatalog(
		nmap.NewAdapter(), httpx.NewAdapter(), nuclei.NewAdapter())
	if err != nil {
		logger.Error("cannot assemble tool adapters", zapErr(err))
		return errRuntime{err: err}
	}
	// I3（04 §4）：授权凭证有效时，Scope Kernel 与 Privacy Gateway 真实接入
	// Ingest 的执行前置依赖；ScopeService 同步注册（registry.Scope）。
	// Sandbox 依赖仍缺位（I3 清单未含容器编排）—— Execute 在该场景显式
	// UPSTREAM_UNAVAILABLE（I1 语义），不存在绕过校验的执行路径。
	if cfg.Authorization.RoePath != "" {
		// ★ 完整凭证校验（08 §1.3）：targets 段 + authorization 段时间窗。
		//
		// 此前只调 ParseScopeFile，而它**看不到 authorization 段** ——
		// 于是 roe.schema.json 里明确指派给 Scope Kernel 的三条约束
		// （valid_until > valid_from / 跨度 ≤ 90 天 / 当前在窗口内）
		// **一条都没被强制**。后果：一份**已过期**的授权凭证会被接受。
		//
		// 授权有效期是"本次交战被允许的时间窗"，接受过期凭证等于让
		// 授权无限续期 —— 直接违背 08 §1.1 的"无凭证不启动"。
		if err := scopekernel.ValidateROEFile(
			cfg.Authorization.RoePath, time.Now().UTC()); err != nil {
			logger.Error("authorization credential rejected", zapErr(err))
			return errAuth{err: err}
		}
		scope, err := scopekernel.ParseScopeFile(cfg.Authorization.RoePath)
		if err != nil {
			logger.Error("cannot parse roe scope", zapErr(err))
			return errConfig{err: err}
		}
		kernel := scopekernel.NewKernel(scope, netResolverAdapter{net.DefaultResolver}, scopekernel.RateLimit{PerMinute: 120})
		gw := gateway.NewGateway()
		registry.Ingest = ingest.NewService(ingestCatalog, ingest.Deps{
			Scope:   scopeCheckerAdapter{kernel: kernel},
			Gateway: gatewayAdapter{gateway: gw},
			// Sandbox 第一版：进程沙箱（无 shell/最小 env/临时 cwd/超时/
			// 输出上限）。容器化部署形态下 alethd 本身运行在专用容器内，
			// 进程边界即容器边界；Docker/Kata 级隔离（M6 §7.1 完整要求）
			// 为 P1 后续项，实现同一 SandboxRunner 接口即可替换。
			Sandbox: ingest.NewProcessSandbox(ingest.DefaultSandboxTimeout),
		}, rawStore)
		registry.Scope = scopekernel.NewServer(kernel)

		// M6 §7.2：SandboxService（05 §6.3，契约 frozen —— SignExecId
		// 是 exec_id 签名的签发面，G-1 验签的对端）。密钥文件固定则
		// 加载（focalplane 公钥可预配）；否则生成临时对并打印公钥。
		execSigner, err := loadExecSigner(cfg)
		if err != nil {
			logger.Error("cannot load sandbox exec signer", zapErr(err))
			return errConfig{err: err}
		}
		registry.Sandbox = ingest.NewSandboxService(
			ingestCatalog, rawStore,
			ingest.NewProcessSandbox(ingest.DefaultSandboxTimeout), execSigner)
		logger.Info("sandbox service wired",
			zap.String("exec_pubkey", execSigner.PublicKeyHex()))
		logger.Info("scope kernel + privacy gateway wired",
			zap.Int("include_rules", len(scope.Include)),
			zap.Int("exclude_rules", len(scope.Exclude)))
	} else {
		// 08 §1.1：无凭证拒绝启动发生在更早的 Authorization Anchor 步骤；
		// 能到这里说明凭证已校验，RoePath 为空只可能出现在测试装配形态。
		registry.Ingest = ingest.NewService(ingestCatalog, ingest.Deps{}, rawStore)
		logger.Info("ingest service wired",
			zap.Strings("adapters", ingestCatalog.Names()),
			zap.Strings("pending_deps", []string{"gateway", "sandbox"}))
	}

	// I2（04 §4）：LedgerService 经 focalplane 代理转发到 Python 侧实现。
	// focalplane server 未配置/未运行时保持 UNIMPLEMENTED 或显式
	// UPSTREAM_UNAVAILABLE（fail-closed）—— 账本不可用时绝不假装校验通过。
	if cfg.Focalplane.Addr != "" {
		proxy, err := focalplane.NewProxy(cfg.Focalplane.Addr)
		if err != nil {
			logger.Error("cannot wire focalplane proxy", zapErr(err))
			return errRuntime{err: err}
		}
		registry.Ledger = proxy

		// I7 的 TerminationService 同样在 Python focalplane
		// （`aletheia/focalplane/arbiter.py`，51 组伪达成用例）。
		//
		// 为什么不在 Go 侧重写：终止仲裁是红线之一（09 §R6），
		// 两套实现必然漂移，而漂移的那一侧就是绕过路径。
		// 因此这里**只转发**。
		termProxy, err := focalplane.NewTerminationProxy(cfg.Focalplane.Addr)
		if err != nil {
			logger.Error("cannot wire termination proxy", zapErr(err))
			return errRuntime{err: err}
		}
		registry.Termination = termProxy
		logger.Info("ledger + termination proxies wired",
			zap.String("focalplane_addr", cfg.Focalplane.Addr))
	} else {
		logger.Info("focalplane not configured; LedgerService stays UNIMPLEMENTED (I2)")
	}

	// I4（04 §4）：M2 心智地图 —— 系统的唯一真源。
	// 打开失败即拒绝启动（fail-closed）：图不可用的会话无法产出可追溯结论，
	// 与"证据存不进去的摄入层不能上线"同一判据。
	graphStore, err := prism.Open(prism.Options{
		DSN:       cfg.Storage.MapFile,
		SessionID: sessionIDFor(cfg),
	})
	if err != nil {
		logger.Error("cannot open mind map", zapErr(err))
		return errRuntime{err: err}
	}
	defer func() { _ = graphStore.Close() }()
	registry.Prism = prism.NewServer(graphStore)
	// 05 §7.1 第 8 步：L0 产出光谱后必须写入地图。装配顺序决定了它只能在这里注入
	// （Prism 依赖 storage 配置，而 ingest 先于它构造）。
	if ingestSvc, ok := registry.Ingest.(*ingest.Service); ok {
		ingestSvc.SetPrism(registry.Prism)
	}
	logger.Info("prism (mind map) wired", zap.String("map_file", cfg.Storage.MapFile))

	// I5（04 §4）：M3 光圈控制 ★核心创新 —— 记忆在图里，上下文只是焦点的投影。
	//
	// 装配失败即拒绝启动：M3 是 L2 唯一的上下文来源（05 §4.1），
	// 它不可用时上层无法装配任何有依据的上下文，服务不应假装可用。
	assembler, err := aperture.New(aperture.Options{
		Graph:     prismGraphAdapter{store: graphStore},
		Conflicts: prismConflictAdapter{store: graphStore},
	})
	if err != nil {
		logger.Error("cannot assemble aperture controller", zapErr(err))
		return errRuntime{err: err}
	}
	registry.Aperture = aperture.NewServer(assembler)
	logger.Info("aperture (M3) wired",
		zap.String("default_stop", aperture.ProfileFor(aperture.DefaultStop).Label))

	// 会话级预算总额（config 的 budget.session_tokens）。
	//
	// 在 Orchestrator 与 Governor 装配**之前**声明：两者共用同一个值 ——
	// 检查点记录的预算状态必须与服务端认可的预算同源，
	// 否则"检查点说还剩一半、Governor 说已熔断"这类矛盾无法排查。
	sessionBudget := cfg.Budget.SessionTokens

	// I6（04 §4）：M5 编排层 —— 规划与调度。
	//
	// 契约硬约束（05 §6.2）：NextReady 不得调用 LLM。本包不引入任何
	// LLM 客户端，且有静态检查测试锁死这一点（orchestrate_test.go 的
	// TestNoLLMClientInPackage）—— 它是"设计上不允许"而非"暂时不做"。
	//
	// 检查点需要 M2 的图版本与 M6 的预算快照（05 §6.2 的
	// CheckpointInfo.graph_version / budget_snapshot_hash）。
	// I6 交付时这两个字段是空的；本次接上适配器。
	registry.Orchestrator = orchestrate.NewServerWithSnapshots(
		newCheckpointSnapshotAdapter(graphStore,
			func(sessionID string) (uint64, uint64, bool, bool) {
				return budgetStateFromGovernor(sessionID, sessionBudget, 0, false)
			}))

	// [contract:2026-11-02] ListSessions 的跨模块状态来源。
	//
	// 编排层只知道"有哪些任务图"，预算在 Governor、finding 计数在
	// Python 侧账本。这里注入适配器，让会话总览（06 页面 1）能显示
	// 真实的预算数字；finding 计数如实留空（见 session_source.go）。
	sessionSrc := newSessionSourceAdapter(
		func(sessionID string) (uint64, uint64, bool, bool) {
			return budgetStateFromGovernor(sessionID, sessionBudget, 0, false)
		})
	if srv, ok := registry.Orchestrator.(*orchestrate.Server); ok {
		srv.SetSessionSource(sessionSrc)
	}
	logger.Info("orchestrator (M5) wired",
		zap.String("next_ready", "deterministic: topological sort + resource constraints"),
		zap.Bool("checkpoint_snapshots_wired", graphStore != nil),
		zap.String("session_source", describeSessionSource(sessionSrc)))

	// I6 补充：GatewayService 的 gRPC 接线。
	//
	// `core/gateway` 在 I3 就实现并测试了（确定性 token 映射 / 回注 /
	// 五类出站扫描），但此前只在**进程内**被 Ingest 消费
	// （`gatewayAdapter`），从未注册为 gRPC 服务 ——
	// `registry.Gateway` 一直是 unimplementedGateway。
	//
	// 这带来两个实际缺口：
	//   1. 前端与其他服务无法查询"某段文本会被脱敏成什么"；
	//   2. 06 的「实时执行流」无法展示脱敏过程。
	//
	// 注册后，会话隔离由 GatewayService 自己按 session_id 管理
	// （与 Ingest 内部那个实例**共享同一份语义**但各自独立的映射表 ——
	// 因为契约没有"跨调用共享映射表"的表达，而共享会让两个入口的
	// token 编号互相干扰）。
	registry.Gateway = gateway.NewServer()
	logger.Info("gateway (privacy) service wired",
		zap.String("note", "tokenize/detokenize/scan_outbound over gRPC"))

	// I6（04 §4）：CostGovernor 的 gRPC 接线（补齐 I3 遗留）。
	//
	// I3 已实现并测试 core/governor（预扣制 + 双阈值熔断），但当时未接
	// gRPC —— registry.Governor 一直是 unimplementedGovernor。04 §I6 的
	// 「成本与预算面板」（06 页面 10）需要它才能显示实时消耗。
	//
	// 预算来源即上面声明的 sessionBudget。未配置时（0）
	// GovernorService 的 Reserve 会 fail-closed 拒绝执行 —— 与
	// 「无预算的会话是一个永不熔断的熔断器」同一判据（M6 §6）。
	registry.Governor = governor.NewServer(func(string) uint64 { return sessionBudget })
	if sessionBudget == 0 {
		logger.Warn("no session token budget configured (budget.session_tokens=0); " +
			"GovernorService will refuse all Reserve calls (fail-closed, M6 §6)")
	} else {
		logger.Info("governor (M6 cost) wired",
			zap.Uint64("session_tokens", sessionBudget))
	}

	// OTel 接线（M6 T6.2）——默认零遥测：装 noop provider，
	// span 会被创建与传递但没有 exporter 接收（07/06 的"默认零遥测"要求）。
	tracingMode := installTracing(cfg.Telemetry.Enabled)
	logger.Info("observability (OTel) wired", zap.String("mode", tracingMode))

	grpcServer := grpc.NewServer(
		grpc.ChainUnaryInterceptor(
			// OTel span 拦截器（M6 T6.2）：为每个调用创建 span，
			// 承载 §8.2 的三条可追溯链路。默认 noop provider ——
			// span 会被创建与传递，但无 exporter 接收（零遥测，D18）。
			obsUnaryInterceptor(),
			// 观测拦截器：把 request 关联到 trace（modules/M6 §8.1）。
			unaryObservabilityInterceptor(logger),
			// 脱敏拦截器（I0 版）：确保出站日志不含真实敏感值。
			// I3 换成真正的 Privacy Gateway 校验（modules/M6 §4.2）。
			unaryRedactionInterceptor(logger),
		),
		grpc.ChainStreamInterceptor(
			obsStreamInterceptor(),
		),
	)
	registry.RegisterAll(grpcServer)

	// reflection：供 grpcurl / buf curl 调试。
	// HTTP/JSON 调试通道（I0 关键决策①的"保留"部分）由它承载。
	reflection.Register(grpcServer)

	healthSrv := health.NewServer()
	healthSrv.SetServingStatus("aleth.v1", healthpb.HealthCheckResponse_SERVING)
	healthpb.RegisterHealthServer(grpcServer, healthSrv)

	// ---- 第 8 步：监听 -----------------------------------------------------
	//
	// Q13 门禁：daemon 默认仅监听 127.0.0.1。
	// 对外监听必须在 config.Validate() 阶段就因缺 TLS 而失败，
	// 因此这里能绑到非回环地址，说明调用方已显式声明且有证书。
	lis, err := net.Listen("tcp", cfg.ListenAddr())
	if err != nil {
		logger.Error("cannot listen", zap.String("addr", cfg.ListenAddr()), zapErr(err))
		return errRuntime{err: err}
	}

	// WebUI 静态资源。I0 先返回一个说明页面，真实资源由 make embed 注入。
	webHandler := newWebUIHandler()

	rootCtx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	// HTTP mux：/grpc 走 gRPC-Web 桥接（WebUI 主界面的 RPC 通道），
	// 其余路径回落 WebUI 静态资源。
	//
	// 请求分流的关键顺序：先注册更具体的 /grpc 前缀，否则 "/" 的
	// SPA handler 会把 gRPC-Web 请求当成前端路由吃掉。
	mux := http.NewServeMux()
	mux.Handle(grpcWebPathPrefix, newGRPCWebHandler(grpcServer))
	mux.Handle("/", webHandler)

	httpServer := &http.Server{
		Handler:           mux,
		ReadHeaderTimeout: 10 * time.Second,
	}

	errCh := make(chan error, 2)

	// I3：gRPC 服务独立端口 Serve —— I0 骨架里 grpcServer 从未 Serve
	//（唯一 listener 被 HTTP/WebUI 占用），gRPC 网络入口实际不存在，
	// 由 stability harness 真实运行时暴露。与 HTTP/WebUI 分端口零歧义。
	grpcLis, err := net.Listen("tcp", cfg.GRPCListenAddr())
	if err != nil {
		logger.Error("cannot listen grpc", zap.String("addr", cfg.GRPCListenAddr()), zapErr(err))
		return errRuntime{err: err}
	}
	go func() {
		logger.Info("grpc server listening", zap.String("addr", cfg.GRPCListenAddr()))
		if err := grpcServer.Serve(grpcLis); err != nil {
			errCh <- err
		}
	}()

	go func() {
		logger.Info("http server listening", zap.String("addr", lis.Addr().String()))
		if err := httpServer.Serve(lis); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- err
		}
	}()

	go func() {
		<-rootCtx.Done()
		logger.Info("shutdown signal received")
		ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		_ = httpServer.Shutdown(ctx)
		grpcServer.GracefulStop()
		logger.Info("alethd stopped")
	}()

	select {
	case err := <-errCh:
		logger.Error("server error", zapErr(err))
		return errRuntime{err: err}
	case <-rootCtx.Done():
		// 等待 GracefulStop 完成。gRPC 的 GracefulStop 在另一个 goroutine 里，
		// 这里给它一点时间。
		time.Sleep(100 * time.Millisecond)
		return nil
	}
}

func requireReadableFile(path string) error {
	info, err := os.Stat(path)
	if err != nil {
		return fmt.Errorf("credential file %q: %w", path, err)
	}
	if info.IsDir() {
		return fmt.Errorf("credential path %q is a directory, want a file", path)
	}
	f, err := os.Open(path)
	if err != nil {
		return fmt.Errorf("credential file %q not readable: %w", path, err)
	}
	_ = f.Close()
	return nil
}

// ---- 退出码映射 ----

// errAuth / errConfig / errRuntime / errScope 是把退出码从错误类型里带出来的载体。
//
// 08 §1.3 的退出码是接口的一部分（CI 与监控按码判断），必须可靠映射。
type (
	errAuth    struct{ err error }
	errConfig  struct{ err error }
	errRuntime struct{ err error }
	errScope   struct{ err error }
)

func (e errAuth) Error() string    { return e.err.Error() }
func (e errConfig) Error() string  { return e.err.Error() }
func (e errRuntime) Error() string { return e.err.Error() }
func (e errScope) Error() string   { return e.err.Error() }

func exitCodeFor(err error) int {
	var (
		a errAuth
		c errConfig
		s errScope
	)
	switch {
	case errors.As(err, &a):
		return exitAuthFailed
	case errors.As(err, &s):
		return exitScopeViolation
	case errors.As(err, &c):
		return exitConfigError
	default:
		return exitRuntimeError
	}
}

// loadExecSigner 按 sandbox.exec_key_file 加载签发私钥；为空时生成临时对。
func loadExecSigner(cfg *config.Config) (*ingest.ExecSigner, error) {
	if path := cfg.Sandbox.ExecKeyFile; path != "" {
		return ingest.LoadExecSignerFromFile(path)
	}
	return ingest.GenerateExecSigner()
}
