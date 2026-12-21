# STP-UI 화면 목록과 영향도

> `python scripts/gen_screen_docs.py`로 생성돼요. 화면 정의(YAML)와 DB 주석에서 만들어지니 직접 고치지 마세요.

## 화면 분류

화면번호 `STP-ABCD`가 곧 분류예요. 첫 자리 A는 대분류(거래가 흘러가는 순서), 둘째 자리까지 AB는 중분류(그 단계에서 다루는 대상), 셋째 자리 C는 같은 대상을 다루는 화면의 순번이에요. 끝자리 D가 0이면 대표 화면이고, 1~9면 그 대표 화면(ABC0)에서 들어가는 딸린 화면이라 메뉴트리에 따로 나오지 않고 아래 표에서 대표 화면 뒤 괄호에 적어요. 조회와 처리는 번호가 아니라 트랜잭션 ID로 갈라요(R 조회, U 처리). 분류는 [menu.yaml](../../src/ministp/ui/menu.yaml) 한 곳에 적고, 서버는 시작할 때 모든 화면번호가 분류에 들어가는지, 화면이 없는 분류가 없는지 확인해요. 왼쪽 메뉴트리와 첫 화면도 이 표를 그대로 그려요. 여러 자산의 화면이 섞인 중분류는 굵게 적은 소제목(주식·채권·단기금융·전 자산)으로 나눠요. 소제목은 메뉴에서 보이는 묶음일 뿐이라 화면번호는 그대로예요.

| 대분류 | 중분류 | 화면 |
|---|---|---|
| **0 시작하기**<br>처음 쓰는 사람과 새 화면을 위한 안내(모든 화면을 메뉴 순서로, 화면코드를 누르면 그 화면으로), 날마다 챙길 일을 모은 공지 캘린더, 업무 흐름·변경 소식·업무 규칙·용어집, 그리고 지금 붙어 있는 시스템 상태 | 01 화면 안내 | [STP-0100](STP-0100.md) 화면 안내 |
|  | 02 공지 | [STP-0200](STP-0200.md) 공지 캘린더 |
|  | 03 업무 흐름 | [STP-0300](STP-0300.md) 업무 흐름 |
|  | 04 변경 소식 | [STP-0400](STP-0400.md) 변경 소식 |
|  | 05 업무 규칙 | [STP-0500](STP-0500.md) 업무 규칙 색인 |
|  | 06 용어집 | [STP-0600](STP-0600.md) 업무 용어집 |
|  | 07 시스템 상태 | [STP-0700](STP-0700.md) 시스템 상태 |
| **1 주문·잔고**<br>주문에서 체결까지, 그리고 지금 들고 있는 것 (IBOR) | 11 잔고 | [STP-1100](STP-1100.md) 실시간 잔고, [STP-1120](STP-1120.md) 포트폴리오 관리 |
|  | 13 주문 준비 | [STP-1300](STP-1300.md) 주문가능 조회, [STP-1310](STP-1310.md) 바스켓 주문 시뮬레이션, [STP-1320](STP-1320.md) 그룹 공동 매수 |
|  | 12 주문·체결 | **주식** [STP-1210](STP-1210.md) 주식 주문, [STP-1230](STP-1230.md) 장부 배분 주문, [STP-1220](STP-1220.md) 체결 배분, **채권** [STP-1240](STP-1240.md) 채권 주문, **단기금융** [STP-1280](STP-1280.md) 단기금융, **전 자산** [STP-1200](STP-1200.md) 주문·체결 블로터 |
|  | 14 명세 | [STP-1400](STP-1400.md) 보유 명세, [STP-1420](STP-1420.md) 채권 보유 |
| **8 전략 운용**<br>운용역의 전략을 원문과 명세로 버전마다 승인하고, 승인된 규칙만으로 매일 신호를 계산해 결재로 넘겨요. AI는 매매 판단 밖이에요 (R-128, D11) | 81 전략 | [STP-8100](STP-8100.md) 전략 |
|  | 82 실험 | [STP-8200](STP-8200.md) 실험실 |
|  | 83 신호 | [STP-8300](STP-8300.md) 오늘의 신호 |
| **2 대사·평가**<br>증권사와 맞는지, 하루의 값이 얼마인지 | 21 대사 | [STP-2100](STP-2100.md) 일일 대사 결과, [STP-2110](STP-2110.md) 원장 내부 대사, [STP-2120](STP-2120.md) 장부 대사 |
|  | 22 순자산 | [STP-2200](STP-2200.md) 순자산·무오류 현황, [STP-2210](STP-2210.md) 순자산 이력 |
|  | 23 가격 검증 | [STP-2300](STP-2300.md) 시세 추이, [STP-2310](STP-2310.md) 평가가격 |
|  | 24 마감 점검 | [STP-2400](STP-2400.md) 마감 점검 |
| **3 원장·회계**<br>기록된 이벤트와 그 분개, 거기서 나온 계좌 현황 (ABOR) | 31 원장 | [STP-3100](STP-3100.md) 원장 조회 |
|  | 32 분개 | [STP-3200](STP-3200.md) 분개 조회 |
|  | 33 시산표 | [STP-3300](STP-3300.md) 시산표 (딸린 화면 [STP-3301](STP-3301.md) 종목별 보조원장) |
|  | 34 계좌 현황 | [STP-3400](STP-3400.md) 예수금·결제 현황 |
| **4 기준정보**<br>위 세 단계가 함께 쓰는, 내가 정해 코드로 둔 거래 기준과 분개 모형, 계좌 등록 정보, 공통코드, 기관 (보유와 잔액은 1~3에 있어요) | 43 거래 기준 | [STP-4300](STP-4300.md) 거래 기준, [STP-4310](STP-4310.md) 자산군 분류 |
|  | 44 계좌 관리 | [STP-4400](STP-4400.md) 계좌 관리, [STP-4410](STP-4410.md) 장부 관리, [STP-4420](STP-4420.md) 매핑 관리 (딸린 화면 [STP-4421](STP-4421.md) 법인 정보 이력) |
|  | 45 회계 기준 | [STP-4500](STP-4500.md) 분개 모형 |
|  | 46 공통코드 | [STP-4600](STP-4600.md) 코드 관리, [STP-4610](STP-4610.md) 용어 사전 |
|  | 47 기관 | [STP-4700](STP-4700.md) 기관 정보 (딸린 화면 [STP-4701](STP-4701.md) 기관 외부 적재) |
| **7 시장 데이터**<br>시장과 외부 기관이 정하고 우리는 받아 오기만 하는 값. 종목 마스터, DART 공시, 업종지수·현재가 (앞으로 환율, 다른 자산) | 71 종목 | [STP-7100](STP-7100.md) 종목정보 (딸린 화면 [STP-7101](STP-7101.md) 마스터 적재 이력, [STP-7102](STP-7102.md) 채권 현금흐름), [STP-7110](STP-7110.md) ETF 구성종목 |
|  | 72 공시·기업 | [STP-7200](STP-7200.md) 공시·기업 |
|  | 73 시세·지수 | [STP-7300](STP-7300.md) 시세·지수 |
| **5 운용 통제**<br>주문이 나가기 전의 결재, 사용자와 그 권한(화면 권한·결재 권한), 주문 전 검증이 읽는 투자 지침 한도, 지분 공시 보고 일정. 승인 없는 주문은 나가지 않아요 (D9, R-99~101, R-107, R-123, R-155) | 51 주문 결재 | [STP-5100](STP-5100.md) 주문 결재 (딸린 화면 [STP-5101](STP-5101.md) 주문지의 줄) |
|  | 52 사용자·권한 | [STP-5200](STP-5200.md) 사용자·권한 |
|  | 53 투자 지침 | [STP-5300](STP-5300.md) 투자 지침 |
|  | 54 제도 보고 | [STP-5400](STP-5400.md) 공시 보고 일정 |
| **6 성과**<br>원장과 순자산에서 나온 결과. 입출금은 수익률에 섞이지 않아요 | 61 수익률 | [STP-6100](STP-6100.md) 수익률 |
| **9 AI 지원**<br>AI에게 맡긴 일과 그 결과, 도구·블록, 업무 통제(법인 설정·킬 스위치·위임)와 운영(모델·한도·작업자). AI는 매매 판단 밖이에요 (R-129~R-132, D11) | 91 작업함 | [STP-9100](STP-9100.md) AI 작업함 |
|  | 92 도구·블록 | [STP-9200](STP-9200.md) 도구·블록 |
|  | 93 AI 통제·기록 | [STP-9300](STP-9300.md) AI 통제, [STP-9310](STP-9310.md) AI 호출 기록 |
|  | 94 AI 운영 | [STP-9400](STP-9400.md) AI 운영 |
|  | 95 개발 요청 | [STP-9500](STP-9500.md) 개발 요청, [STP-9510](STP-9510.md) 개발 관리 |

## 화면

| 화면번호 | 화면명 | 그리드 | 트랜잭션 |
|---|---|---|---|
| [STP-0100](STP-0100.md) | 화면 안내 | 4 | `STP0100R01`, `STP0100R02`, `STP0100R03`, `STP0100R04` |
| [STP-0200](STP-0200.md) | 공지 캘린더 | 7 | `STP0200R01`, `STP0200R02`, `STP0200R03`, `STP0200R04`, `STP0200R05`, `STP0200R06`, `STP0200R07`, `STP0200U01`, `STP0200U02`, `STP0200U03`, `STP0200U04`, `STP0200U05` |
| [STP-0300](STP-0300.md) | 업무 흐름 | 2 | `STP0300R01`, `STP0300R02` |
| [STP-0400](STP-0400.md) | 변경 소식 | 3 | `STP0400R01`, `STP0400R02`, `STP0400R03` |
| [STP-0500](STP-0500.md) | 업무 규칙 색인 | 3 | `STP0500R01`, `STP0500R02`, `STP0500R03` |
| [STP-0600](STP-0600.md) | 업무 용어집 | 3 | `STP0600R01`, `STP0600R03`, `STP0600R02` |
| [STP-0700](STP-0700.md) | 시스템 상태 | 1 | `STP0700R01` |
| [STP-1100](STP-1100.md) | 실시간 잔고 | 3 | `STP1100R02`, `STP1100R01` |
| [STP-1120](STP-1120.md) | 포트폴리오 관리 | 7 | `STP1120R01`, `STP1120R02`, `STP1120R04`, `STP1120R05`, `STP1120R03`, `STP1120R06`, `STP1120R07`, `STP1120U02`, `STP1120U01`, `STP1120U03`, `STP1120U04` |
| [STP-1200](STP-1200.md) | 주문·체결 블로터 | 6 | `STP1200R01`, `STP1200R02`, `STP1200R03`, `STP1200R04` |
| [STP-1210](STP-1210.md) | 주식 주문 | 2 | `STP1210R01`, `STP1210R02`, `STP1210U01`, `STP1210U02` |
| [STP-1220](STP-1220.md) | 체결 배분 | 7 | `STP1220R06`, `STP1220R07`, `STP1220R02`, `STP1220R01`, `STP1220R03`, `STP1220R04`, `STP1220U02`, `STP1220U01`, `STP1220U03`, `STP1220U04` |
| [STP-1230](STP-1230.md) | 장부 배분 주문 | 3 | `STP1230R01`, `STP1230R04`, `STP1230R02`, `STP1230U01`, `STP1230U02` |
| [STP-1240](STP-1240.md) | 채권 주문 | 2 | `STP1240R01`, `STP1240R02`, `STP1240U01`, `STP1240U02`, `STP1240U03`, `STP1240U04`, `STP1240U05`, `STP1240U06` |
| [STP-1280](STP-1280.md) | 단기금융 | 5 | `STP1280R01`, `STP1280R02`, `STP1280R03`, `STP1280R04`, `STP1280R05`, `STP1280U01`, `STP1280U02`, `STP1280U04`, `STP1280U03`, `STP1280U05`, `STP1280U06`, `STP1280U07`, `STP1280U08` |
| [STP-1300](STP-1300.md) | 주문가능 조회 | 2 | `STP1300R02`, `STP1300R01` |
| [STP-1310](STP-1310.md) | 바스켓 주문 시뮬레이션 | 3 | `STP1310R01`, `STP1310R02`, `STP1310U01`, `STP1310U02`, `STP1310U03` |
| [STP-1320](STP-1320.md) | 그룹 공동 매수 | 4 | `STP1320R01`, `STP1320R02`, `STP1320R04`, `STP1320R05`, `STP1320U01` |
| [STP-1400](STP-1400.md) | 보유 명세 | 2 | `STP1400R06`, `STP1400R07` |
| [STP-1420](STP-1420.md) | 채권 보유 | 4 | `STP1420R01`, `STP1420R02`, `STP1420R03`, `STP1420R04` |
| [STP-2100](STP-2100.md) | 일일 대사 결과 | 2 | `STP2100R02`, `STP2100R01`, `STP2100U01` |
| [STP-2110](STP-2110.md) | 원장 내부 대사 | 3 | `STP2110R01`, `STP2110R02` |
| [STP-2120](STP-2120.md) | 장부 대사 | 1 | `STP2120R01` |
| [STP-2200](STP-2200.md) | 순자산·무오류 현황 | 1 | `STP2200R01` |
| [STP-2210](STP-2210.md) | 순자산 이력 | 2 | `STP2210R01`, `STP2210R02` |
| [STP-2300](STP-2300.md) | 시세 추이 | 2 | `STP2300R01`, `STP2300R02` |
| [STP-2310](STP-2310.md) | 평가가격 | 1 | `STP2310R01`, `STP2310U01`, `STP2310U02`, `STP2310U03`, `STP2310U04` |
| [STP-2400](STP-2400.md) | 마감 점검 | 2 | `STP2400R01`, `STP2400R02`, `STP2400U01`, `STP2400U02` |
| [STP-3100](STP-3100.md) | 원장 조회 | 3 | `STP3100R01`, `STP3100R02` |
| [STP-3200](STP-3200.md) | 분개 조회 | 2 | `STP3200R01`, `STP3200R02` |
| [STP-3300](STP-3300.md) | 시산표 | 1 | `STP3300R01` |
| [STP-3301](STP-3301.md) | 종목별 보조원장 | 2 | `STP3301R01`, `STP3301R02` |
| [STP-3400](STP-3400.md) | 예수금·결제 현황 | 6 | `STP3400R01`, `STP3400R02`, `STP3400R03`, `STP3400R04`, `STP3400R05`, `STP3400R06`, `STP3400U01`, `STP3400U02`, `STP3400U03` |
| [STP-4300](STP-4300.md) | 거래 기준 | 6 | `STP4300R01`, `STP4300R06`, `STP4300R02`, `STP4300R03`, `STP4300R04`, `STP4300R05` |
| [STP-4310](STP-4310.md) | 자산군 분류 | 4 | `STP4310R02`, `STP4310R03`, `STP4310R01`, `STP4310R04`, `STP4310U01`, `STP4310U02` |
| [STP-4400](STP-4400.md) | 계좌 관리 | 3 | `STP4400R01`, `STP4400R02`, `STP4400R03`, `STP4400U01`, `STP4400U02`, `STP4400U03` |
| [STP-4410](STP-4410.md) | 장부 관리 | 2 | `STP4410R01`, `STP4410R02`, `STP4410U01`, `STP4410U02`, `STP4410U05`, `STP4410U03`, `STP4410U04` |
| [STP-4420](STP-4420.md) | 매핑 관리 | 6 | `STP4420R01`, `STP4420R02`, `STP4420R03`, `STP4420R04`, `STP4420R05`, `STP4420R06`, `STP4420U01`, `STP4420U03`, `STP4420U02`, `STP4420U06`, `STP4420U04`, `STP4420U05`, `STP4420U07`, `STP4420U08` |
| [STP-4421](STP-4421.md) | 법인 정보 이력 | 1 | `STP4421R01` |
| [STP-4500](STP-4500.md) | 분개 모형 | 6 | `STP4500R01`, `STP4500R02`, `STP4500R03`, `STP4500R04`, `STP4500R06`, `STP4500R05`, `STP4500U01`, `STP4500U02`, `STP4500U03`, `STP4500U04`, `STP4500U05`, `STP4500U06`, `STP4500U07` |
| [STP-4600](STP-4600.md) | 코드 관리 | 2 | `STP4600R01`, `STP4600R02`, `STP4600U01`, `STP4600U02`, `STP4600U03`, `STP4600U04` |
| [STP-4610](STP-4610.md) | 용어 사전 | 2 | `STP4610R01`, `STP4610R02`, `STP4610U01`, `STP4610U02` |
| [STP-4700](STP-4700.md) | 기관 정보 | 4 | `STP4700R01`, `STP4700R02`, `STP4700R03`, `STP4700R04`, `STP4700U01`, `STP4700U04`, `STP4700U02`, `STP4700U03`, `STP4700U06`, `STP4700U07`, `STP4700U05` |
| [STP-4701](STP-4701.md) | 기관 외부 적재 | 2 | `STP4701R01`, `STP4701R02`, `STP4701U01`, `STP4701U02` |
| [STP-5100](STP-5100.md) | 주문 결재 | 5 | `STP5100R01`, `STP5100R02`, `STP5100R04`, `STP5100R05`, `STP5100R06`, `STP5100U01`, `STP5100U02`, `STP5100U03`, `STP5100U04`, `STP5100U05` |
| [STP-5101](STP-5101.md) | 주문지의 줄 | 3 | `STP5101R01`, `STP5101R02` |
| [STP-5200](STP-5200.md) | 사용자·권한 | 9 | `STP5200R01`, `STP5200R03`, `STP5200R04`, `STP5200R02`, `STP5200R05`, `STP5200R06`, `STP5200R07`, `STP5200R08`, `STP5200U01`, `STP5200U04`, `STP5200U12`, `STP5200U05`, `STP5200U13`, `STP5200U02`, `STP5200U03`, `STP5200U06`, `STP5200U07`, `STP5200U08`, `STP5200U09`, `STP5200U10`, `STP5200U11` |
| [STP-5300](STP-5300.md) | 투자 지침 | 13 | `STP5300R01`, `STP5300R02`, `STP5300R03`, `STP5300R04`, `STP5300R07`, `STP5300R05`, `STP5300R06`, `STP5300R08`, `STP5300R09`, `STP5300R10`, `STP5300R11`, `STP5300R12`, `STP5300U01`, `STP5300U02`, `STP5300U04`, `STP5300U05`, `STP5300U03`, `STP5300U06`, `STP5300U07` |
| [STP-5400](STP-5400.md) | 공시 보고 일정 | 8 | `STP5400R01`, `STP5400R02`, `STP5400R03`, `STP5400R04`, `STP5400R06`, `STP5400R05`, `STP5400R07`, `STP5400R08`, `STP5400U01`, `STP5400U02`, `STP5400U03`, `STP5400U04`, `STP5400U05`, `STP5400U06`, `STP5400U07`, `STP5400U08` |
| [STP-6100](STP-6100.md) | 수익률 | 2 | `STP6100R01`, `STP6100R02` |
| [STP-7100](STP-7100.md) | 종목정보 | 12 | `STP7100R03`, `STP7100R06`, `STP7100R07`, `STP7100R08` |
| [STP-7101](STP-7101.md) | 마스터 적재 이력 | 2 | `STP7101R01`, `STP7101R02` |
| [STP-7102](STP-7102.md) | 채권 현금흐름 | 2 | `STP7102R01`, `STP7102R02` |
| [STP-7110](STP-7110.md) | ETF 구성종목 | 2 | `STP7110R01`, `STP7110R02` |
| [STP-7200](STP-7200.md) | 공시·기업 | 4 | `STP7200R01`, `STP7200R03`, `STP7200R02`, `STP7200R04` |
| [STP-7300](STP-7300.md) | 시세·지수 | 2 | `STP7300R01`, `STP7300R02` |
| [STP-8100](STP-8100.md) | 전략 | 4 | `STP8100R01`, `STP8100R02`, `STP8100R03`, `STP8100R04`, `STP8100U01`, `STP8100U02`, `STP8100U07`, `STP8100U03`, `STP8100U04`, `STP8100U05`, `STP8100U06` |
| [STP-8200](STP-8200.md) | 실험실 | 3 | `STP8200R01`, `STP8200R02`, `STP8200R03`, `STP8200U01` |
| [STP-8300](STP-8300.md) | 오늘의 신호 | 4 | `STP8300R01`, `STP8300R02`, `STP8300R03`, `STP8300R04`, `STP8300U01` |
| [STP-9100](STP-9100.md) | AI 작업함 | 4 | `STP9100R01`, `STP9100R02`, `STP9100R04`, `STP9100R03`, `STP9100U01`, `STP9100U02`, `STP9100U04`, `STP9100U03` |
| [STP-9200](STP-9200.md) | 도구·블록 | 7 | `STP9200R01`, `STP9200R02`, `STP9200R03`, `STP9200R04`, `STP9200R05`, `STP9200R06`, `STP9200R07`, `STP9200U01` |
| [STP-9300](STP-9300.md) | AI 통제 | 7 | `STP9300R01`, `STP9300R02`, `STP9300R03`, `STP9300R07`, `STP9300R04`, `STP9300R05`, `STP9300R06`, `STP9300U01`, `STP9300U02`, `STP9300U03`, `STP9300U09`, `STP9300U10`, `STP9300U04`, `STP9300U05`, `STP9300U06`, `STP9300U07`, `STP9300U08` |
| [STP-9310](STP-9310.md) | AI 호출 기록 | 5 | `STP9310R01`, `STP9310R02`, `STP9310R03`, `STP9310R04`, `STP9310R05` |
| [STP-9400](STP-9400.md) | AI 운영 | 8 | `STP9400R01`, `STP9400R02`, `STP9400R03`, `STP9400R04`, `STP9400R05`, `STP9400R06`, `STP9400R07`, `STP9400R08`, `STP9400U01`, `STP9400U02`, `STP9400U03`, `STP9400U04`, `STP9400U05` |
| [STP-9500](STP-9500.md) | 개발 요청 | 3 | `STP9500R01`, `STP9500R02`, `STP9500R03`, `STP9500U02`, `STP9500U03`, `STP9500U04`, `STP9500U05`, `STP9500U06`, `STP9500U01`, `STP9500U07` |
| [STP-9510](STP-9510.md) | 개발 관리 | 4 | `STP9510R01`, `STP9510R02`, `STP9510R03`, `STP9510R04`, `STP9510U01`, `STP9510U02`, `STP9510U03`, `STP9510U04`, `STP9510U05`, `STP9510U06`, `STP9510U07`, `STP9510U08`, `STP9510U09`, `STP9510U10`, `STP9510U11` |

## 바로 가기 창 (Ctrl+K)

어느 화면에서나 Ctrl+K로 열어 화면번호나 화면명을 넣고 Enter로 옮겨 가요. 조회조건이 찾기 팝업으로 받는 코드는 그 코드로 화면을 바로 열 수 있어요(여러 화면이 받으면 다음 단계에서 화면을 골라요).

| 찾는 것 | 목록을 주는 트랜잭션 | 열 수 있는 화면 (넘기는 조회조건) |
|---|---|---|
| 화면 | - | 화면 66개 모두 |
| 종목 | `STP1300R03` | STP-1300 주문가능 조회(`symbol`), STP-3100 원장 조회(`symbol`), STP-3200 분개 조회(`symbol`) |

## 영향도: DB 컬럼 → 화면

스키마를 바꾸기 전에 이 표에서 그 컬럼을 쓰는 화면을 확인해요.

| DB 컬럼 | 한글명 | 쓰는 화면·그리드 |
|---|---|---|
| `account_allocation_history.actor` | 바꾼 사람 | STP-4400 allocation_history |
| `account_allocation_history.at` | 기록 시각 | STP-4400 allocation_history |
| `account_allocation_history.reason` | 사유 | STP-4400 accounts 버튼 allocation, STP-4400 allocation_history |
| `account_allocation_history.uses_books` | 장부 배분 여부 | STP-4400 allocation_history |
| `account_allocation_v.uses_books` | 장부 배분 여부 | STP-4400 accounts |
| `account_guides.account_id` | 계좌 ID | STP-5300 accounts, STP-5300 mapping, STP-5300 mapping 버튼 assign, STP-5300 mapping 버튼 unassign |
| `account_guides.effective_from` | 적용 시작일 | STP-5300 accounts, STP-5300 mapping, STP-5300 mapping 버튼 assign, STP-5300 mapping 버튼 unassign |
| `account_guides.guide_id` | 지침 ID | STP-5300 mapping, STP-5300 mapping 버튼 assign, STP-5300 mapping 버튼 unassign |
| `account_guides.reason` | 사유 | STP-5300 accounts, STP-5300 mapping 버튼 assign, STP-5300 mapping 버튼 unassign |
| `account_guides.set_by` | 정한 사람 | STP-5300 accounts |
| `account_status_history.effective_from` | 적용 시작일 | STP-4400 accounts 버튼 status, STP-4400 accounts 버튼 close, STP-4400 status_history |
| `account_status_history.reason` | 사유 | STP-4400 accounts 버튼 status, STP-4400 accounts 버튼 close, STP-4400 status_history |
| `account_status_history.status` | 상태 | STP-4400 accounts 버튼 status, STP-4400 accounts 버튼 close, STP-4400 status_history |
| `account_status_v.status` | 현재 상태 | STP-3400 account, STP-4400 accounts, STP-4420 all_accounts, STP-4420 mapped_accounts, STP-4420 accounts |
| `accounts_chart.code` | 계정코드 | STP-2210 bridge, STP-3300 trial |
| `accounts_chart.name` | 계정명 | STP-1420 book_entries, STP-2210 bridge, STP-3200 journal, STP-3300 trial |
| `accounts_chart_history.created_at` | 기록 시각 | STP-4500 chart_history |
| `accounts_chart_history.id` | 행 번호 | STP-4500 chart_history |
| `accounts_chart_history.in_use` | 사용 여부 | STP-4500 chart_history |
| `accounts_chart_history.name` | 계정명 | STP-4500 chart 버튼 add, STP-4500 chart 버튼 edit, STP-4500 chart_history |
| `accounts_chart_history.reason` | 사유 | STP-4500 chart 버튼 add, STP-4500 chart 버튼 edit, STP-4500 chart 버튼 delete, STP-4500 chart_history |
| `accounts_chart_history.set_by` | 바꾼 사람 | STP-4500 chart_history |
| `accounts_chart_v.changed_at` | 마지막 변경 시각 | STP-4500 chart |
| `accounts_chart_v.code` | 계정코드 | STP-4500 chart, STP-4500 chart 버튼 edit, STP-4500 chart 버튼 delete |
| `accounts_chart_v.in_use` | 사용 여부 | STP-4500 chart |
| `accounts_chart_v.name` | 계정명 | STP-4500 chart |
| `accounts_chart_v.normal_side` | 정상잔액 방향 | STP-4500 chart |
| `accounts_chart_v.parent_code` | 상위 계정 | STP-4500 chart, STP-4500 chart 버튼 add |
| `ai_calls.cache_read_tokens` | 캐시 읽기 토큰 | STP-9310 calls |
| `ai_calls.called_at` | 호출 시각 | STP-9310 calls |
| `ai_calls.cost_usd` | 비용 | STP-9310 calls, STP-9400 usage |
| `ai_calls.cost_won` | 비용 | STP-9100 calls, STP-9310 calls, STP-9400 usage |
| `ai_calls.elapsed_ms` | 걸린 시간 | STP-9100 calls, STP-9310 calls |
| `ai_calls.error` | 오류 | STP-9100 calls, STP-9310 calls |
| `ai_calls.id` | 호출 번호 | STP-9100 calls, STP-9310 calls |
| `ai_calls.input_tokens` | 입력 토큰 | STP-9100 calls, STP-9310 calls, STP-9400 usage |
| `ai_calls.job_date` | 요청일 | STP-9100 calls, STP-9310 calls |
| `ai_calls.masked` | 마스킹 항목 수 | STP-9100 calls, STP-9310 calls |
| `ai_calls.model` | 모델 | STP-9100 calls, STP-9310 calls |
| `ai_calls.output_tokens` | 출력 토큰 | STP-9100 calls, STP-9310 calls, STP-9400 usage |
| `ai_calls.rounds` | 왕복 수 | STP-9100 calls, STP-9310 calls |
| `ai_calls.worker_id` | 작업자 | STP-9310 calls |
| `ai_company_settings.ai_enabled` | AI 사용 | STP-9300 settings, STP-9300 settings 버튼 edit, STP-9300 setting_history |
| `ai_company_settings.attach_files` | 첨부 파일 반출 | STP-9300 settings, STP-9300 settings 버튼 edit, STP-9300 setting_history |
| `ai_company_settings.company_id` | 법인 ID | STP-9300 settings, STP-9300 settings 버튼 edit, STP-9300 setting_history |
| `ai_company_settings.external_llm` | 외부 LLM 반출 | STP-9300 settings, STP-9300 settings 버튼 edit, STP-9300 setting_history |
| `ai_company_settings.mandates_allowed` | 자동 실행 위임 허용 | STP-9300 settings, STP-9300 settings 버튼 edit, STP-9300 setting_history |
| `ai_company_settings.mask_accounts` | 계좌번호 가림 | STP-9300 settings, STP-9300 settings 버튼 edit, STP-9300 setting_history |
| `ai_company_settings.mask_names` | 이름 가림 | STP-9300 settings, STP-9300 settings 버튼 edit, STP-9300 setting_history |
| `ai_company_settings.reason` | 사유 | STP-9300 settings, STP-9300 settings 버튼 edit, STP-9300 setting_history |
| `ai_company_settings.set_at` | 바꾼 시각 | STP-9300 settings, STP-9300 setting_history |
| `ai_company_settings.set_by` | 바꾼 사람 | STP-9300 settings, STP-9300 setting_history |
| `ai_job_reviews.note` | 메모 | STP-9100 jobs 버튼 review |
| `ai_jobs.account_id` | 계좌 ID | STP-9100 jobs, STP-9310 calls |
| `ai_jobs.job_date` | 요청일 | STP-9100 jobs, STP-9100 jobs 버튼 answer, STP-9100 jobs 버튼 review, STP-9100 jobs 버튼 cancel, STP-9400 checks |
| `ai_jobs.job_no` | LLM 요청번호 | STP-9100 jobs, STP-9100 jobs 버튼 answer, STP-9100 jobs 버튼 review, STP-9100 jobs 버튼 cancel, STP-9400 checks |
| `ai_jobs.prompt` | 요청 | STP-9100 jobs, STP-9100 jobs 버튼 ask |
| `ai_jobs.requested_at` | 요청 시각 | STP-9100 jobs, STP-9400 checks |
| `ai_jobs.requested_by` | 요청자 | STP-9100 jobs, STP-9310 calls, STP-9400 checks |
| `ai_jobs.strategy_id` | 전략 ID | STP-9100 jobs, STP-9100 jobs 버튼 ask |
| `ai_kill_switch.reason` | 사유 | STP-9300 kill, STP-9300 kill 버튼 stop, STP-9300 kill 버튼 resume |
| `ai_kill_switch.set_at` | 바꾼 시각 | STP-9300 kill |
| `ai_kill_switch.set_by` | 바꾼 사람 | STP-9300 kill |
| `ai_limits.daily_calls` | 하루 호출 수 | STP-9400 limits, STP-9400 limits 버튼 add, STP-9400 limits 버튼 edit |
| `ai_limits.daily_cost_won` | 하루 비용 | STP-9400 limits, STP-9400 limits 버튼 add, STP-9400 limits 버튼 edit |
| `ai_limits.reason` | 사유 | STP-9400 limits, STP-9400 limits 버튼 add, STP-9400 limits 버튼 edit, STP-9400 limits 버튼 clear |
| `ai_limits.scope` | 범위 | STP-9400 limits |
| `ai_limits.scope_key` | 범위 키 | STP-9400 limits, STP-9400 limits 버튼 add, STP-9400 limits 버튼 edit, STP-9400 limits 버튼 clear |
| `ai_limits.set_at` | 바꾼 시각 | STP-9400 limits |
| `ai_limits.set_by` | 바꾼 사람 | STP-9400 limits |
| `ai_model_settings.job_kind` | 작업 종류 | STP-9400 models |
| `ai_model_settings.max_tokens` | 최대 출력 토큰 | STP-9400 models, STP-9400 models 버튼 edit, STP-9400 model_history |
| `ai_model_settings.model` | 모델 | STP-9400 models, STP-9400 models 버튼 edit, STP-9400 model_history |
| `ai_model_settings.reason` | 사유 | STP-9400 models, STP-9400 models 버튼 edit, STP-9400 model_history |
| `ai_model_settings.set_at` | 바꾼 시각 | STP-9400 models, STP-9400 model_history |
| `ai_model_settings.set_by` | 바꾼 사람 | STP-9400 models, STP-9400 model_history |
| `ai_source_settings.reason` | 사유 | STP-9300 source, STP-9300 source 버튼 allow, STP-9300 source 버튼 block |
| `ai_source_settings.set_at` | 바꾼 시각 | STP-9300 source |
| `ai_source_settings.set_by` | 바꾼 사람 | STP-9300 source |
| `ai_worker_events.host` | PC | STP-9400 workers |
| `ai_worker_events.worker_id` | 작업자 | STP-9400 workers |
| `allocation_fixes.exec_id` | 체결 ID | STP-1220 fills 버튼 fix, STP-1220 fixes |
| `allocation_fixes.fix_date` | 요청일 | STP-1220 fixes, STP-1220 fixes 버튼 approve, STP-1220 fixes 버튼 reject |
| `allocation_fixes.fix_no` | 정정 번호 | STP-1220 fixes, STP-1220 fixes 버튼 approve, STP-1220 fixes 버튼 reject |
| `allocation_fixes.from_book` | 빼는 장부 | STP-1220 fills 버튼 fix, STP-1220 fixes |
| `allocation_fixes.qty` | 옮기는 수량 | STP-1220 fills 버튼 fix, STP-1220 fixes |
| `allocation_fixes.reason` | 정정 사유 | STP-1220 fills 버튼 fix, STP-1220 fixes |
| `allocation_fixes.requested_by` | 요청한 사람 | STP-1220 fixes |
| `allocation_fixes.to_book` | 받는 장부 | STP-1220 fills 버튼 fix, STP-1220 fixes |
| `allocation_fixes.trade_date` | 체결일 | STP-1220 fixes |
| `allocation_fixes_v.decided_by` | 결정한 사람 | STP-1220 fixes |
| `allocation_fixes_v.decision_reason` | 결정 사유 | STP-1220 fixes |
| `allocation_fixes_v.status` | 상태 | STP-1220 fixes |
| `allocation_ratios.created_at` | 기록 시각 | STP-4410 ratios |
| `allocation_ratios.created_by` | 만든 사람 | STP-4410 ratios |
| `allocation_ratios.name` | 비율표명 | STP-4410 ratios, STP-4410 ratios 버튼 add |
| `allocation_ratios.ratio_id` | 비율표 ID | STP-4410 ratios, STP-4410 ratios 버튼 stop, STP-4410 ratios 버튼 default |
| `allocation_ratios_v.books` | 구성 | STP-4410 ratios |
| `allocation_ratios_v.in_use` | 사용 여부 | STP-4410 ratios |
| `allocation_ratios_v.is_default` | 기본 비율표 여부 | STP-4410 ratios |
| `allocation_symbol_targets.class_code` | 자산군 | STP-1120 symbols 버튼 set_symbols |
| `allocation_symbol_targets.symbol` | 종목코드 | STP-1120 symbol_targets |
| `allocation_symbol_targets.weight_pct` | 자산군 안 비중 | STP-1120 symbol_targets |
| `allocation_target_sets.created_at` | 기록 시각 | STP-5300 target_history |
| `allocation_target_sets.effective_from` | 적용 시작일 | STP-1120 symbols 버튼 set_symbols, STP-5300 target_guides, STP-5300 targets, STP-5300 targets 버튼 set, STP-5300 target_history |
| `allocation_target_sets.guide_id` | 지침 ID | STP-5300 targets 버튼 set |
| `allocation_target_sets.reason` | 사유 | STP-1120 symbols 버튼 set_symbols, STP-5300 targets, STP-5300 targets 버튼 set, STP-5300 target_history |
| `allocation_target_sets.set_by` | 정한 사람 | STP-5300 targets, STP-5300 target_history |
| `allocation_target_sets.set_id` | 목표 번호 | STP-5300 target_history |
| `allocation_targets.class_code` | 자산군 | STP-5300 targets |
| `allocation_targets.lower_pct` | 하한 | STP-1120 classes, STP-5300 targets |
| `allocation_targets.over_buy` | 상한 초과 매수 | STP-5300 targets |
| `allocation_targets.rep_symbol` | 대표 종목 | STP-1120 classes, STP-5300 targets |
| `allocation_targets.target_pct` | 목표 | STP-1120 classes, STP-5300 targets |
| `allocation_targets.upper_pct` | 상한 | STP-1120 classes, STP-5300 targets |
| `announcement_rules.body` | 내용 | STP-0200 rules, STP-0200 rules 버튼 add, STP-0200 rules 버튼 edit |
| `announcement_rules.created_at` | 기록 시각 | STP-0200 versions |
| `announcement_rules.on_date` | 날짜 | STP-0200 rules, STP-0200 rules 버튼 add, STP-0200 rules 버튼 edit |
| `announcement_rules.rule_id` | 공지 ID | STP-0200 items, STP-0200 rules, STP-0200 rules 버튼 add, STP-0200 rules 버튼 edit, STP-0200 rules 버튼 delete, STP-0200 versions |
| `announcement_rules.set_by` | 등록한 사람 | STP-0200 versions |
| `announcement_rules.title` | 제목 | STP-0200 rules, STP-0200 rules 버튼 add, STP-0200 rules 버튼 edit, STP-0200 versions |
| `announcement_rules.until_date` | 끝 날짜 | STP-0200 rules, STP-0200 rules 버튼 add, STP-0200 rules 버튼 edit |
| `announcement_rules.version` | 판 | STP-0200 rules, STP-0200 versions |
| `app_user_credentials.pw_hash` | 비밀번호 해시 | STP-5200 users 버튼 password |
| `app_user_credentials.reason` | 사유 | STP-5200 users 버튼 password |
| `app_user_profiles.dept` | 부서 | STP-5200 users 버튼 add, STP-5200 users 버튼 profile |
| `app_user_profiles.effective_from` | 적용 시작일 | STP-5200 users 버튼 profile, STP-5200 users 버튼 retire |
| `app_user_profiles.name` | 이름 | STP-5200 users 버튼 profile |
| `app_user_profiles.reason` | 사유 | STP-5200 users 버튼 profile, STP-5200 users 버튼 retire |
| `app_user_profiles.status` | 상태 | STP-5200 users 버튼 profile |
| `app_users.created_at` | 등록 시각 | STP-5200 users |
| `app_users.name` | 이름 | STP-5200 users 버튼 add |
| `app_users.user_id` | 사용자 ID | STP-5200 users, STP-5200 users 버튼 add, STP-5200 users 버튼 profile, STP-5200 users 버튼 password, STP-5200 users 버튼 retire, STP-5200 users 버튼 unlock, STP-5200 all_users |
| `app_users_v.dept` | 부서 | STP-5200 users, STP-5200 all_users, STP-5200 members |
| `app_users_v.name` | 이름 | STP-5200 users, STP-5200 all_users, STP-5200 members |
| `app_users_v.status` | 상태 | STP-5200 users, STP-5200 all_users |
| `asset_recons.base_date` | 기준일 | STP-1280 rounds, STP-1280 rounds 버튼 typed |
| `asset_recons.broker_amount` | 증권사 금액 | STP-1280 groups |
| `asset_recons.created_by` | 입력자 | STP-1280 rounds |
| `asset_recons.group_code` | 자산 묶음 | STP-1280 groups |
| `asset_recons.ledger_amount` | 원장 금액 | STP-1280 groups |
| `asset_recons.round_no` | 회차 | STP-1280 rounds |
| `asset_recons.source` | 출처 | STP-1280 rounds |
| `block_request_events.acted_at` | 처리 시각 | STP-9200 request_history |
| `block_request_events.acted_by` | 처리자 | STP-9200 request_history |
| `block_request_events.note` | 메모 | STP-9200 requests 버튼 status, STP-9200 request_history |
| `block_request_links.job_date` | 요청일 | STP-9200 links |
| `block_request_links.linked_at` | 연결 시각 | STP-9200 links |
| `block_request_links.linked_by` | 연결한 사람 | STP-9200 links |
| `block_request_links.quote` | 원문에서 | STP-9200 links |
| `block_request_links.strategy_id` | 전략 ID | STP-9200 links |
| `block_requests.block_code` | 블록 | STP-9200 blocks, STP-9200 requests |
| `block_requests.created_at` | 만든 시각 | STP-9200 requests |
| `block_requests.created_by` | 만든 사람 | STP-9200 requests |
| `block_requests.request_id` | 요청서 ID | STP-9200 requests, STP-9200 requests 버튼 status |
| `block_requests.summary` | 내용 | STP-9200 requests |
| `bond_cashflows.isin` | 종목번호 | STP-7102 flows |
| `bond_cashflows.period_end` | 이자 기간 끝일 | STP-7102 flows |
| `bond_cashflows.period_start` | 이자 기간 시작일 | STP-7102 flows |
| `bond_cashflows.seq` | 회차 | STP-7102 flows |
| `bond_issues.bond_class` | 채권 분류 | STP-7100 bond |
| `bond_issues.coupon_rate` | 표면이율 | STP-1420 holdings, STP-7100 bond |
| `bond_issues.interest_months` | 이자 지급 주기 | STP-7100 bond |
| `bond_issues.isin` | 종목번호 | STP-7100 bond |
| `bond_issues.issue_date` | 발행일 | STP-7100 bond |
| `bond_issues.maturity_date` | 만기일 | STP-1420 holdings, STP-7100 bond |
| `bond_issues.name` | 종목명 | STP-1200 bonds, STP-1240 orders, STP-1420 holdings, STP-1420 book_holdings, STP-2310 prices, STP-5100 bonds, STP-7100 bond |
| `bond_issues.version` | 버전 | STP-7100 bond |
| `bond_order_acks.order_no` | 증권사 주문번호 | STP-1200 bonds, STP-1240 orders |
| `bond_order_approvals.reason` | 사유 | STP-1240 orders 버튼 reject, STP-1240 orders 버튼 cancel, STP-5100 bonds 버튼 bond_reject |
| `bond_order_requests.book_id` | 받을 장부 | STP-1240 orders, STP-1240 orders 버튼 request, STP-1240 orders 버튼 send, STP-5100 bonds |
| `bond_order_requests.created_by` | 작성자 | STP-1240 orders, STP-5100 bonds |
| `bond_order_requests.face` | 주문 액면 | STP-1200 bonds, STP-1240 orders, STP-1240 orders 버튼 request, STP-1240 orders 버튼 send, STP-5100 bonds |
| `bond_order_requests.limit_price` | 지정가 | STP-1240 orders, STP-1240 orders 버튼 request, STP-1240 orders 버튼 send, STP-5100 bonds |
| `bond_order_requests.request_no` | 요청 번호 | STP-1200 bonds, STP-1240 orders, STP-5100 bonds |
| `bond_order_requests.side` | 매매구분 | STP-1200 bonds, STP-1240 orders, STP-1240 orders 버튼 request, STP-1240 orders 버튼 send, STP-5100 bonds |
| `bond_order_requests.symbol` | 종목번호 | STP-1200 bonds, STP-1240 orders, STP-1240 orders 버튼 request, STP-1240 orders 버튼 send, STP-5100 bonds |
| `bond_order_requests.trade_date` | 주문일 | STP-1200 bonds, STP-1240 orders, STP-5100 bonds |
| `bond_order_requests_v.approved_by` | 승인자 | STP-1240 orders, STP-5100 bonds |
| `bond_order_requests_v.last_reason` | 마지막 사유 | STP-1240 orders, STP-5100 bonds |
| `bond_order_requests_v.status` | 상태 | STP-1240 orders, STP-5100 bonds |
| `bond_orders.client_id` | 내부 주문번호 | STP-1200 bonds, STP-1240 orders, STP-5100 bonds |
| `bond_orders.side` | 매매구분 | STP-1240 fills |
| `bond_position_ledger.accrued_delta` | 미수수익 증감 | STP-1420 moves |
| `bond_position_ledger.cost_delta` | 장부금액 증감 | STP-1420 moves |
| `bond_position_ledger.date` | 일자 | STP-1200 bond_fills, STP-1240 fills, STP-1420 moves |
| `bond_position_ledger.event_seq` | 원장 이벤트 순번 | STP-1420 moves |
| `bond_position_ledger.face_delta` | 액면 증감 | STP-1420 moves |
| `bond_position_ledger.interest` | 이자수익 | STP-1420 moves |
| `bond_position_ledger.kind` | 변동 유형 | STP-1420 moves |
| `bond_position_ledger.realized_pnl` | 처분손익 | STP-1240 fills, STP-1420 moves |
| `bond_position_ledger.ref_id` | 참조 번호 | STP-1420 moves |
| `bond_position_ledger.tax` | 원천징수세액 | STP-1240 fills, STP-1420 moves |
| `bond_positions_v.book_cost` | 장부금액 | STP-1420 holdings |
| `bond_positions_v.face` | 보유 액면 | STP-1420 holdings, STP-1420 book_holdings |
| `bond_positions_v.symbol` | 종목번호 | STP-1420 holdings, STP-1420 book_holdings |
| `book_cash_move_requests.amount` | 금액 | STP-3400 moves, STP-3400 moves 버튼 add |
| `book_cash_move_requests.from_book` | 보내는 장부 | STP-3400 moves |
| `book_cash_move_requests.memo` | 적요 | STP-3400 moves, STP-3400 moves 버튼 add |
| `book_cash_move_requests.move_date` | 대체일 | STP-3400 moves, STP-3400 moves 버튼 approve, STP-3400 moves 버튼 reject |
| `book_cash_move_requests.move_no` | 대체 요청 번호 | STP-3400 moves, STP-3400 moves 버튼 approve, STP-3400 moves 버튼 reject |
| `book_cash_move_requests.requested_at` | 요청 시각 | STP-3400 moves |
| `book_cash_move_requests.requested_by` | 요청한 사람 | STP-3400 moves |
| `book_cash_move_requests.to_book` | 받는 장부 | STP-3400 moves |
| `book_cash_move_requests_v.decided_by` | 결정한 사람 | STP-3400 moves |
| `book_cash_move_requests_v.decision_reason` | 결정 사유 | STP-3400 moves |
| `book_cash_move_requests_v.status` | 상태 | STP-3400 moves |
| `book_guides.book_id` | 장부 ID | STP-5300 budgets 버튼 book_assign, STP-5300 budgets 버튼 book_unassign |
| `book_guides.created_at` | 기록 시각 | STP-5300 book_history |
| `book_guides.effective_from` | 적용 시작일 | STP-5300 budgets 버튼 book_assign, STP-5300 budgets 버튼 book_unassign, STP-5300 book_history |
| `book_guides.guide_id` | 지침 ID | STP-5300 budgets, STP-5300 budgets 버튼 book_assign, STP-5300 budgets 버튼 book_unassign, STP-5300 book_history |
| `book_guides.reason` | 사유 | STP-5300 budgets 버튼 book_assign, STP-5300 budgets 버튼 book_unassign, STP-5300 book_history |
| `book_guides.set_by` | 정한 사람 | STP-5300 book_history |
| `broker_snapshots.kind` | 유형 | STP-2100 days, STP-2100 조회조건 |
| `broker_snapshots.taken_at` | 수신 시각 | STP-2100 results |
| `cash_ledger.amount` | 금액 | STP-3100 cash |
| `cash_ledger.date` | 일자 | STP-3100 cash |
| `cash_ledger.reason` | 사유 | STP-3100 cash |
| `code_groups.description` | 코드 그룹 설명 | STP-4600 groups 버튼 group_add |
| `code_groups.group_id` | 코드 그룹 ID | STP-4600 groups, STP-4600 groups 버튼 group_add |
| `code_groups.name` | 코드 그룹명 | STP-4600 groups, STP-4600 groups 버튼 group_add |
| `code_groups.used_by` | 쓰는 곳 | STP-4600 groups |
| `common_codes.code` | 코드 | STP-4600 codes, STP-4600 codes 버튼 add, STP-4600 codes 버튼 rename, STP-4600 codes 버튼 delete, STP-4600 codes 버튼 restore |
| `common_codes.description` | 코드 설명 | STP-4600 codes, STP-4600 codes 버튼 add, STP-4600 codes 버튼 rename |
| `common_codes.group_id` | 코드 그룹 ID | STP-4600 codes 버튼 add, STP-4600 codes 버튼 rename, STP-4600 codes 버튼 delete, STP-4600 codes 버튼 restore |
| `common_codes.in_use` | 사용 여부 | STP-4600 codes, STP-4600 codes 버튼 delete, STP-4600 codes 버튼 restore |
| `common_codes.name` | 코드명 | STP-4600 codes, STP-4600 codes 버튼 add, STP-4600 codes 버튼 rename |
| `companies.alias` | 법인 별칭 | STP-1320 plan, STP-1320 members, STP-4400 accounts, STP-4410 books, STP-4420 companies, STP-4420 companies 버튼 add, STP-9300 settings, STP-9300 setting_history |
| `companies.company_id` | 법인 ID | STP-1400 units, STP-4410 books, STP-4420 companies, STP-4420 companies 버튼 add, STP-4420 companies 버튼 profile, STP-4420 companies 버튼 erp_code, STP-4420 accounts, STP-4421 조회조건 |
| `company_accounts.code` | 법인 계정코드 | STP-3200 journal |
| `company_accounts.name` | 법인 계정명 | STP-3200 journal |
| `company_erp_codes.effective_from` | 적용 시작일 | STP-4420 companies 버튼 erp_code |
| `company_erp_codes.erp_company_code` | ERP 회사코드 | STP-4420 companies, STP-4420 companies 버튼 add, STP-4420 companies 버튼 erp_code |
| `company_erp_codes.reason` | 사유 | STP-4420 companies 버튼 erp_code |
| `company_hold_purposes.company_id` | 법인 ID | STP-5400 purposes, STP-5400 purposes 버튼 purpose |
| `company_hold_purposes.effective_from` | 적용시작일 | STP-5400 purposes, STP-5400 purposes 버튼 purpose |
| `company_hold_purposes.purpose` | 보유 목적 | STP-5400 purposes, STP-5400 purposes 버튼 purpose |
| `company_hold_purposes.reason` | 사유 | STP-5400 purposes, STP-5400 purposes 버튼 purpose |
| `company_hold_purposes.set_by` | 바꾼 사람 | STP-5400 purposes |
| `company_hold_purposes.symbol` | 종목코드 | STP-5400 purposes, STP-5400 purposes 버튼 purpose |
| `company_institutions.company_id` | 법인 ID | STP-4700 institutions |
| `company_profiles.biz_reg_no` | 사업자등록번호 | STP-4420 companies 버튼 profile, STP-4421 profiles |
| `company_profiles.created_at` | 기록 시각 | STP-4421 profiles |
| `company_profiles.effective_from` | 적용 시작일 | STP-4420 companies 버튼 profile, STP-4421 profiles |
| `company_profiles.fiscal_end_month` | 결산월 | STP-4420 companies, STP-4420 companies 버튼 profile, STP-4421 profiles |
| `company_profiles.legal_name` | 법인명 | STP-4420 companies, STP-4420 companies 버튼 profile, STP-4421 profiles |
| `company_profiles.reason` | 사유 | STP-4420 companies 버튼 profile, STP-4421 profiles |
| `dev_evidence.body` | 내용 | STP-9500 trail 버튼 evidence, STP-9510 trail 버튼 evidence |
| `dev_evidence.request_no` | 요청번호 | STP-9500 trail 버튼 evidence, STP-9510 trail 버튼 evidence |
| `dev_evidence.title` | 제목 | STP-9500 trail 버튼 evidence, STP-9510 trail 버튼 evidence |
| `dev_evidence.url` | 링크 | STP-9500 trail 버튼 evidence, STP-9510 trail 버튼 evidence |
| `dev_records.branch` | 브랜치 | STP-9510 trail 버튼 develop |
| `dev_records.interpretation_version` | 채택한 해석서 판 | STP-9510 interpretation 버튼 design |
| `dev_records.option_no` | 채택한 대안 | STP-9510 interpretation 버튼 design |
| `dev_records.pr_no` | PR 번호 | STP-9510 trail 버튼 develop |
| `dev_request_texts.body` | 요청 내용 | STP-9500 requests 버튼 edit, STP-9500 requests 버튼 add |
| `dev_request_texts.due_date` | 희망 시행일 | STP-9500 requests, STP-9500 requests 버튼 edit, STP-9500 requests 버튼 add, STP-9510 requests |
| `dev_request_texts.title` | 제목 | STP-9500 requests, STP-9500 requests 버튼 edit, STP-9500 requests 버튼 add, STP-9510 requests |
| `dev_requests.request_no` | 요청번호 | STP-9500 requests, STP-9500 requests 버튼 edit, STP-9500 requests 버튼 delete, STP-9500 requests 버튼 pass, STP-9500 requests 버튼 fail, STP-9500 requests 버튼 close, STP-9510 requests, STP-9510 requests 버튼 accept, STP-9510 requests 버튼 return, STP-9510 requests 버튼 reject, STP-9510 requests 버튼 cancel, STP-9510 interpretation 버튼 ai, STP-9510 interpretation 버튼 skip, STP-9510 interpretation 버튼 design, STP-9510 trail 버튼 develop, STP-9510 trail 버튼 test, STP-9510 trail 버튼 release |
| `dev_requests.requested_by` | 요청자 | STP-9500 requests, STP-9510 requests |
| `dev_requests.requested_on` | 요청일 | STP-9500 requests, STP-9510 requests |
| `disclosure_dues.due_kind` | 기한 방식 | STP-5400 rules 버튼 add, STP-5400 dues, STP-5400 dues 버튼 due |
| `disclosure_dues.due_n` | 기한 숫자 N | STP-5400 rules 버튼 add, STP-5400 dues, STP-5400 dues 버튼 due |
| `disclosure_dues.effective_from` | 적용시작일 | STP-5400 dues, STP-5400 dues 버튼 due |
| `disclosure_dues.purpose` | 보유 목적 | STP-5400 dues, STP-5400 dues 버튼 due |
| `disclosure_dues.reason` | 사유 | STP-5400 dues, STP-5400 dues 버튼 due |
| `disclosure_dues.rule_code` | 기준선 코드 | STP-5400 dues, STP-5400 dues 버튼 due |
| `disclosure_dues.set_by` | 바꾼 사람 | STP-5400 dues |
| `disclosure_events.company_id` | 법인 ID | STP-5400 events |
| `disclosure_events.due_date` | 보고 기한 | STP-5400 events |
| `disclosure_events.event_date` | 사건일 | STP-5400 events |
| `disclosure_events.symbol` | 종목코드 | STP-5400 events |
| `disclosure_filings.dart_no` | DART 접수번호 | STP-5400 events, STP-5400 events 버튼 file |
| `disclosure_filings.filed_on` | 제출일 | STP-5400 events, STP-5400 events 버튼 file |
| `disclosure_filings.note` | 메모 | STP-5400 events 버튼 file |
| `disclosure_rule_versions.basis` | 근거 | STP-5400 rules, STP-5400 rules 버튼 add, STP-5400 rules 버튼 edit, STP-5400 rule_history |
| `disclosure_rule_versions.created_at` | 기록 시각 | STP-5400 rule_history |
| `disclosure_rule_versions.effective_from` | 적용시작일 | STP-5400 rules, STP-5400 rules 버튼 add, STP-5400 rules 버튼 edit, STP-5400 rules 버튼 delete, STP-5400 rule_history |
| `disclosure_rule_versions.id` | 행 번호 | STP-5400 rule_history |
| `disclosure_rule_versions.in_use` | 사용 여부 | STP-5400 rules, STP-5400 rules 버튼 edit, STP-5400 rules 버튼 delete, STP-5400 rule_history |
| `disclosure_rule_versions.name` | 보고 이름 | STP-5400 rules, STP-5400 rules 버튼 add, STP-5400 rules 버튼 edit, STP-5400 rule_history |
| `disclosure_rule_versions.reason` | 사유 | STP-5400 rules, STP-5400 rules 버튼 add, STP-5400 rules 버튼 edit, STP-5400 rules 버튼 delete, STP-5400 rule_history |
| `disclosure_rule_versions.set_by` | 바꾼 사람 | STP-5400 rules, STP-5400 rule_history |
| `disclosure_rule_versions.step_pct` | 다시 보고하는 변동폭 | STP-5400 rules 버튼 add, STP-5400 rules 버튼 edit |
| `disclosure_rule_versions.threshold_pct` | 기준선 | STP-5400 rules 버튼 add, STP-5400 rules 버튼 edit |
| `disclosure_rules.method` | 계산 방식 | STP-5400 rules, STP-5400 rules 버튼 add |
| `disclosure_rules.rule_code` | 기준선 코드 | STP-5400 rules, STP-5400 rules 버튼 add, STP-5400 rules 버튼 edit, STP-5400 rules 버튼 delete |
| `etf_pdf_items.comp_code` | 구성종목 코드 | STP-7110 items |
| `etf_pdf_items.comp_name` | 구성종목명 | STP-7110 items |
| `etf_pdf_items.is_other` | 기타 묶음 여부 | STP-7110 items |
| `etf_pdf_items.line_no` | 줄 번호 | STP-7110 items |
| `etf_pdf_items.shares` | CU당 수량 | STP-7110 items |
| `etf_pdf_items.value` | CU당 평가금액 | STP-7110 items |
| `etf_pdf_items.weight` | 비중 | STP-7110 items |
| `etf_pdf_loads.base_date` | 기준일 | STP-7110 etfs |
| `etf_pdf_loads.etf_symbol` | ETF 종목코드 | STP-7110 etfs |
| `etf_pdf_loads.load_id` | 적재 번호 | STP-7110 etfs |
| `etf_pdf_loads.nav` | NAV | STP-7110 etfs |
| `etf_pdf_loads.reported_count` | ETF 기본의 구성종목 수 | STP-7110 etfs |
| `etf_pdf_loads.source` | 출처 | STP-7110 etfs |
| `execution_allocations.assigned_by` | 장부를 지정한 사람 | STP-1220 req_fills |
| `execution_allocations.commission` | 배분 수수료 | STP-1220 fills |
| `execution_allocations.exec_id` | 체결 ID | STP-1220 fills |
| `execution_allocations.qty` | 배분 수량 | STP-1220 req_fills, STP-1220 fills |
| `execution_allocations.taxes` | 배분 세금 | STP-1220 fills |
| `group_order_requests.account_id` | 계좌 ID | STP-1320 members |
| `group_order_requests.amount` | 계좌 금액 | STP-1320 members |
| `group_order_requests.request_no` | 요청 번호 | STP-1320 members |
| `group_order_requests.trade_date` | 주문일 | STP-1320 members |
| `group_orders.created_at` | 작성 시각 | STP-1320 groups |
| `group_orders.created_by` | 작성자 | STP-1320 groups |
| `group_orders.group_date` | 그룹 주문일 | STP-1320 groups |
| `group_orders.side` | 매매구분 | STP-1320 groups, STP-1320 조회조건 |
| `group_orders.total_amount` | 총 주문금액 | STP-1320 groups |
| `group_orders_v.approved` | 승인 계좌 수 | STP-1320 groups |
| `group_orders_v.requests` | 계좌 수 | STP-1320 groups |
| `group_orders_v.status` | 그룹 상태 | STP-1320 groups |
| `guide_limits.created_at` | 기록 시각 | STP-5300 history |
| `guide_limits.effective_from` | 적용 시작일 | STP-5300 limits, STP-5300 limits 버튼 set, STP-5300 history |
| `guide_limits.guide_id` | 지침 ID | STP-5300 limits 버튼 set |
| `guide_limits.limit_kind` | 한도 종류 코드 | STP-5300 limits, STP-5300 limits 버튼 set, STP-5300 usage, STP-5300 book_usage |
| `guide_limits.limit_value` | 한도 | STP-5300 limits 버튼 set |
| `guide_limits.reason` | 사유 | STP-5300 limits, STP-5300 limits 버튼 set, STP-5300 history |
| `guide_limits.set_by` | 정한 사람 | STP-5300 limits, STP-5300 history |
| `institution_ids.effective_from` | 적용 시작일 | STP-4700 institutions 버튼 ident, STP-4700 ids |
| `institution_ids.load_id` | 적재 번호 | STP-4700 ids |
| `institution_ids.reason` | 사유 | STP-4700 institutions 버튼 ident, STP-4700 ids |
| `institution_ids.scheme` | 식별자 종류 | STP-4700 institutions 버튼 ident, STP-4700 ids |
| `institution_ids.source` | 출처 | STP-4700 ids |
| `institution_ids.value` | 식별자 값 | STP-4700 institutions 버튼 ident, STP-4700 ids |
| `institution_industries.business_type` | 업태 | STP-4700 institutions 버튼 industry |
| `institution_industries.effective_from` | 적용 시작일 | STP-4700 institutions 버튼 industry |
| `institution_industries.industry_name` | 업종명 | STP-4700 institutions, STP-4700 institutions 버튼 industry |
| `institution_industries.ksic_code` | 업종 코드 | STP-4700 institutions, STP-4700 institutions 버튼 industry |
| `institution_industries.reason` | 사유 | STP-4700 institutions 버튼 industry |
| `institution_listings.effective_from` | 적용 시작일 | STP-4700 institutions 버튼 listing |
| `institution_listings.market` | 상장 시장 | STP-4700 institutions, STP-4700 institutions 버튼 listing |
| `institution_listings.reason` | 사유 | STP-4700 institutions 버튼 listing |
| `institution_listings.stock_code` | 거래코드 | STP-4700 institutions, STP-4700 institutions 버튼 listing |
| `institution_load_ends.reason` | 사유 | STP-4701 loads 버튼 discard |
| `institution_load_items.after` | 받은 값 | STP-4701 items |
| `institution_load_items.before` | 지금 값 | STP-4701 items |
| `institution_load_items.field` | 항목 | STP-4701 items |
| `institution_load_items.inst_id` | 기관 ID | STP-4701 items |
| `institution_load_items.item_no` | 줄 번호 | STP-4701 items |
| `institution_load_items.kind` | 차이 구분 | STP-4701 items |
| `institution_load_items.note` | 판단 | STP-4701 items |
| `institution_load_items.subject` | 대상 | STP-4701 items |
| `institution_loads.load_id` | 적재 번호 | STP-4701 조회조건 |
| `institution_loads_v.as_of` | 기준일 | STP-4701 loads |
| `institution_loads_v.change_count` | 변경 | STP-4701 loads |
| `institution_loads_v.file_rows` | 파일 행 수 | STP-4701 loads |
| `institution_loads_v.load_id` | 적재 번호 | STP-4701 loads, STP-4701 loads 버튼 apply, STP-4701 loads 버튼 discard |
| `institution_loads_v.new_count` | 신규 | STP-4701 loads |
| `institution_loads_v.sha256` | 받은 파일 SHA-256 | STP-4701 loads |
| `institution_loads_v.source` | 출처 | STP-4701 loads |
| `institution_loads_v.status` | 상태 | STP-4701 loads |
| `institution_loads_v.unmatched_count` | 못 맞춤 | STP-4701 loads |
| `institution_profiles.effective_from` | 적용 시작일 | STP-4700 institutions 버튼 add, STP-4700 institutions 버튼 rename |
| `institution_profiles.name` | 기관명 | STP-4700 institutions, STP-4700 institutions 버튼 add, STP-4700 institutions 버튼 rename |
| `institution_profiles.reason` | 사유 | STP-4700 institutions 버튼 rename |
| `institution_roles.effective_from` | 적용 시작일 | STP-4700 institutions 버튼 role |
| `institution_roles.reason` | 사유 | STP-4700 institutions 버튼 role |
| `institution_roles.role` | 역할 | STP-4700 institutions 버튼 add, STP-4700 institutions 버튼 role |
| `institutions.inst_class` | 기관 상세 분류 | STP-4700 institutions, STP-4700 institutions 버튼 add |
| `institutions.inst_id` | 기관 ID | STP-4700 institutions, STP-4700 institutions 버튼 ident, STP-4700 institutions 버튼 rename, STP-4700 institutions 버튼 role, STP-4700 institutions 버튼 listing, STP-4700 institutions 버튼 industry, STP-4700 institutions 버튼 issuer |
| `institutions.inst_type` | 기관 구분 | STP-4700 institutions, STP-4700 institutions 버튼 add |
| `instrument_asset_classes.class_code` | 자산군 | STP-1120 classes, STP-1120 symbols, STP-1120 plan, STP-4310 symbols, STP-4310 symbols 버튼 set, STP-4310 history, STP-4310 classes |
| `instrument_asset_classes.created_at` | 기록 시각 | STP-4310 history |
| `instrument_asset_classes.effective_from` | 적용 시작일 | STP-4310 symbols, STP-4310 symbols 버튼 set, STP-4310 symbols 버튼 hint, STP-4310 history |
| `instrument_asset_classes.reason` | 사유 | STP-4310 symbols, STP-4310 symbols 버튼 set, STP-4310 symbols 버튼 hint, STP-4310 history |
| `instrument_asset_classes.set_by` | 정한 사람 | STP-4310 symbols, STP-4310 history |
| `instrument_asset_classes.subclass_code` | 상세분류 | STP-4310 symbols, STP-4310 symbols 버튼 set, STP-4310 history, STP-4310 subclasses |
| `instrument_asset_classes.symbol` | 종목코드 | STP-4310 symbols, STP-4310 symbols 버튼 set, STP-4310 symbols 버튼 hint |
| `instrument_issuers.effective_from` | 적용 시작일 | STP-4700 institutions 버튼 issuer |
| `instrument_issuers.reason` | 사유 | STP-4700 institutions 버튼 issuer |
| `instrument_issuers.symbol` | 종목코드 | STP-4700 institutions 버튼 issuer |
| `instrument_master.load_id` | 적재 번호 | STP-7100 attrs, STP-7100 stock_attrs, STP-7100 etf_attrs, STP-7100 etn_attrs, STP-7100 other_attrs |
| `instrument_master.market` | 시장 | STP-7100 instruments, STP-7100 stock, STP-7100 etf, STP-7100 etn, STP-7100 other |
| `instrument_master.name` | 종목명 | STP-7100 instruments, STP-7100 stock, STP-7100 etf, STP-7100 etn, STP-7100 other, STP-7101 changes |
| `instrument_master.sec_group` | 증권그룹 구분 | STP-7100 instruments, STP-7100 stock, STP-7100 etf, STP-7100 etn, STP-7100 other, STP-7100 조회조건, STP-7101 changes |
| `instrument_master.symbol` | 단축코드 | STP-7100 instruments, STP-7100 stock, STP-7100 etf, STP-7100 etn, STP-7100 other, STP-7101 changes |
| `instrument_master_match_v.status` | 대조 결과 | STP-7100 instruments, STP-7100 stock, STP-7100 etf, STP-7100 etn, STP-7100 other |
| `instruments.asset_type` | 상품 유형 | STP-1100 holdings, STP-1120 members, STP-1120 symbols, STP-1200 orders, STP-1200 lines, STP-1210 lines, STP-1220 progress, STP-1220 req_fills, STP-1220 fills, STP-1220 unallocated, STP-1220 fixes, STP-1230 lines, STP-1300 symbols, STP-1310 basket, STP-1310 plan, STP-1320 basket, STP-1320 plan, STP-1400 positions, STP-2120 recon, STP-2300 symbols, STP-3301 symbols, STP-3400 settlements, STP-4300 fees, STP-4300 ticks, STP-4310 symbols, STP-5100 requests, STP-5100 lines, STP-5100 books, STP-5101 lines, STP-5400 events, STP-5400 related, STP-7200 issuers, STP-7300 quotes, STP-8200 fills, STP-8300 lines, STP-9100 plan |
| `instruments.market` | 시장 | STP-4300 fees, STP-7100 조회조건, STP-7200 issuers |
| `instruments.name` | 종목명 | STP-1100 holdings, STP-1120 members, STP-1200 orders, STP-1200 lines, STP-1210 lines, STP-1220 progress, STP-1220 req_fills, STP-1220 fills, STP-1220 unallocated, STP-1220 fixes, STP-1230 lines, STP-1300 symbols, STP-1310 basket, STP-1310 plan, STP-1320 basket, STP-1320 plan, STP-1400 positions, STP-2120 recon, STP-2300 symbols, STP-3301 symbols, STP-3400 settlements, STP-4310 symbols, STP-5100 requests, STP-5100 lines, STP-5100 books, STP-5101 lines, STP-5400 events, STP-5400 related, STP-7200 issuers, STP-7300 quotes, STP-8200 fills, STP-8300 lines, STP-9100 plan |
| `instruments.symbol` | 종목코드 | STP-0200 items, STP-0200 rules, STP-0200 preview, STP-1100 holdings, STP-1120 members, STP-1120 symbols, STP-1120 plan, STP-1220 progress, STP-1220 req_fills, STP-1220 fills, STP-1220 fixes, STP-1220 조회조건, STP-1300 symbols, STP-1300 조회조건, STP-1310 basket, STP-1310 plan, STP-1320 basket, STP-1320 plan, STP-1400 positions, STP-2120 recon, STP-2300 symbols, STP-3100 events, STP-3100 조회조건, STP-3200 events, STP-3200 조회조건, STP-3301 symbols, STP-3400 settlements, STP-7200 issuers, STP-7300 quotes, STP-8200 fills, STP-8300 lines, STP-9100 plan |
| `investment_guides.created_at` | 등록 시각 | STP-5300 guides |
| `investment_guides.created_by` | 만든 사람 | STP-5300 guides |
| `investment_guides.description` | 설명 | STP-5300 guides, STP-5300 guides 버튼 add |
| `investment_guides.guide_id` | 지침 ID | STP-5300 guides, STP-5300 guides 버튼 add, STP-5300 target_guides |
| `investment_guides.name` | 지침 이름 | STP-5300 guides, STP-5300 guides 버튼 add, STP-5300 mapping, STP-5300 budgets, STP-5300 book_history, STP-5300 target_guides |
| `journal_entries.date` | 회계일 | STP-3200 journal |
| `journal_entries.entry_id` | 전표 번호 | STP-3200 journal |
| `journal_entries.kind` | 전표 유형 | STP-4500 templates |
| `journal_entries.reverses_entry_id` | 역분개 대상 전표 번호 | STP-3200 journal |
| `journal_lines.account_code` | 계정코드 | STP-3200 journal |
| `journal_lines.credit` | 대변 금액 | STP-3200 journal |
| `journal_lines.debit` | 차변 금액 | STP-3200 journal |
| `journal_template_lines.account_code` | 보여 줄 계정 | STP-4500 lines 버튼 line |
| `journal_template_versions.asset_type` | 자산 유형 조건 | STP-4500 templates 버튼 add, STP-4500 templates 버튼 edit |
| `journal_template_versions.code` | 모형 코드 | STP-4500 templates 버튼 edit, STP-4500 templates 버튼 delete |
| `journal_template_versions.created_at` | 기록 시각 | STP-4500 history |
| `journal_template_versions.effective_from` | 적용시작일 | STP-4500 templates, STP-4500 templates 버튼 add, STP-4500 templates 버튼 edit, STP-4500 templates 버튼 delete, STP-4500 lines 버튼 line, STP-4500 history |
| `journal_template_versions.id` | 버전 번호 | STP-4500 history |
| `journal_template_versions.in_use` | 사용 여부 | STP-4500 history |
| `journal_template_versions.market` | 시장 조건 | STP-4500 templates 버튼 add, STP-4500 templates 버튼 edit |
| `journal_template_versions.name` | 이벤트명 | STP-4500 templates 버튼 add, STP-4500 templates 버튼 edit, STP-4500 history |
| `journal_template_versions.note` | 참고 | STP-4500 templates 버튼 add, STP-4500 templates 버튼 edit |
| `journal_template_versions.reason` | 사유 | STP-4500 templates 버튼 add, STP-4500 templates 버튼 edit, STP-4500 templates 버튼 delete, STP-4500 lines 버튼 line, STP-4500 history |
| `journal_template_versions.set_by` | 바꾼 사람 | STP-4500 history |
| `journal_templates.base_code` | 바탕 기본 모형 | STP-4500 templates |
| `ledger_books.book_id` | 장부 ID | STP-1220 progress, STP-1220 req_fills, STP-1220 fills, STP-1230 books, STP-1400 units, STP-1420 book_holdings, STP-3200 events, STP-3300 trial, STP-3301 symbols, STP-3301 moves, STP-3400 book_cash, STP-4410 books, STP-4420 all_books, STP-4420 mapped_books, STP-5100 books, STP-5300 budgets |
| `ledger_books.fund_source` | 자금 출처·사업부 | STP-1220 progress, STP-1220 fills, STP-1230 books, STP-3400 book_cash, STP-4410 books, STP-4410 books 버튼 add, STP-4420 all_books, STP-4420 all_books 버튼 add, STP-4420 mapped_books, STP-5100 books, STP-5300 budgets |
| `ledger_books.is_default` | 기본 장부 여부 | STP-4410 books, STP-4420 all_books, STP-4420 mapped_books |
| `ledger_books.name` | 장부명 | STP-1220 progress, STP-1220 req_fills, STP-1220 fills, STP-1230 books, STP-3400 book_cash, STP-4410 books, STP-4410 books 버튼 add, STP-4420 all_books, STP-4420 all_books 버튼 add, STP-4420 mapped_books, STP-5100 books, STP-5300 budgets |
| `ledger_books.opened_on` | 개설일 | STP-4410 books, STP-4420 all_books |
| `ledger_books.purpose` | 보유 목적 | STP-1220 req_fills, STP-1220 fills, STP-1230 books, STP-1420 book_holdings, STP-3400 book_cash, STP-4410 books, STP-4410 books 버튼 add, STP-4420 all_books, STP-4420 all_books 버튼 add, STP-4420 mapped_books, STP-5100 books, STP-5300 budgets |
| `ledger_books_v.map_at` | 마지막 매핑 변경 시각 | STP-4420 mapped_books |
| `ledger_books_v.map_by` | 마지막 매핑 변경한 사람 | STP-4420 mapped_books |
| `ledger_events.event_type` | 이벤트 유형 | STP-3100 events, STP-3100 조회조건, STP-3200 events, STP-3200 조회조건, STP-3301 moves, STP-4500 templates |
| `ledger_events.payload` | 이벤트 내용 | STP-3100 events |
| `ledger_events.recorded_at` | 기록 시각 | STP-3100 events |
| `ledger_events.seq` | 이벤트 순번 | STP-3100 events, STP-3100 조회조건, STP-3200 events, STP-3200 조회조건 |
| `limit_kinds.breach_basis` | 위반 기준 근거 | STP-5300 kinds, STP-5300 kinds 버튼 add, STP-5300 kinds 버튼 edit |
| `limit_kinds.breach_value` | 위반 기준 | STP-5300 kinds 버튼 add, STP-5300 kinds 버튼 edit |
| `limit_kinds.description` | 설명 | STP-5300 kinds, STP-5300 kinds 버튼 add, STP-5300 kinds 버튼 edit |
| `limit_kinds.in_use` | 사용 여부 | STP-5300 kinds, STP-5300 kinds 버튼 edit, STP-5300 kinds 버튼 delete |
| `limit_kinds.kind_code` | 한도 종류 코드 | STP-5300 kinds, STP-5300 kinds 버튼 add, STP-5300 kinds 버튼 edit, STP-5300 kinds 버튼 delete |
| `limit_kinds.measure` | 계산 방식 | STP-5300 kinds, STP-5300 kinds 버튼 add |
| `limit_kinds.name` | 한도 종류 이름 | STP-5300 limits, STP-5300 kinds, STP-5300 kinds 버튼 add, STP-5300 kinds 버튼 edit, STP-5300 usage |
| `limit_kinds.sort_order` | 순서 | STP-5300 kinds, STP-5300 kinds 버튼 add, STP-5300 kinds 버튼 edit |
| `login_events.detail` | 내용 | STP-5200 users 버튼 unlock |
| `login_status_v.failures` | 틀린 횟수 | STP-5200 users |
| `login_status_v.last_login` | 마지막 로그인 | STP-5200 users |
| `mandate_confirmations.confirmed_at` | 확인 시각 | STP-9300 mandate_orders |
| `mandate_confirmations.confirmed_by` | 확인자 | STP-9300 mandate_orders |
| `mandate_confirmations.note` | 메모 | STP-9300 mandate_orders, STP-9300 mandate_orders 버튼 confirm |
| `mandate_orders.approved_by` | 위임 승인자 | STP-9300 mandate_orders |
| `mandate_orders.created_at` | 기록 시각 | STP-9300 mandate_orders |
| `mandate_orders.request_no` | 요청 번호 | STP-9300 mandate_orders, STP-9300 mandate_orders 버튼 confirm |
| `mandate_orders.trade_date` | 주문일 | STP-9300 mandate_orders, STP-9300 mandate_orders 버튼 confirm |
| `market_hours.close_time` | 마감 시각 | STP-0200 hours, STP-0200 hours 버튼 add, STP-0200 hours_versions |
| `market_hours.created_at` | 기록 시각 | STP-0200 hours, STP-0200 hours_versions |
| `market_hours.note` | 사유 | STP-0200 hours, STP-0200 hours 버튼 add, STP-0200 hours_versions |
| `market_hours.open_time` | 개장 시각 | STP-0200 hours, STP-0200 hours 버튼 add, STP-0200 hours_versions |
| `market_hours.set_by` | 등록한 사람 | STP-0200 hours, STP-0200 hours_versions |
| `market_hours.trade_date` | 거래일 | STP-0200 hours, STP-0200 hours 버튼 add, STP-0200 hours 버튼 delete, STP-0200 hours_versions |
| `market_hours.version` | 판 | STP-0200 hours, STP-0200 hours_versions |
| `master_loads.base_date` | 기준일 | STP-7101 loads |
| `master_loads.load_id` | 적재 번호 | STP-7101 loads, STP-7101 조회조건 |
| `master_loads.rows_changed` | 변경 | STP-7101 loads |
| `master_loads.rows_delisted` | 빠짐 | STP-7101 loads |
| `master_loads.rows_new` | 신규 | STP-7101 loads |
| `master_loads.rows_total` | 종목 수 | STP-7101 loads |
| `mcp_calls.account_id` | 계좌 ID | STP-9310 mcp |
| `mcp_calls.called_at` | 호출 시각 | STP-9310 mcp |
| `mcp_calls.called_by` | 부른 사람 | STP-9310 mcp |
| `mcp_calls.client` | 클라이언트 | STP-9310 mcp |
| `mcp_calls.elapsed_ms` | 걸린 시간 | STP-9310 mcp |
| `mcp_calls.error` | 오류 | STP-9310 mcp |
| `mcp_calls.id` | 호출 번호 | STP-9310 mcp |
| `mcp_calls.masked` | 마스킹 항목 수 | STP-9310 mcp |
| `mcp_calls.rows_out` | 내보낸 행 수 | STP-9310 mcp |
| `mcp_calls.session_id` | MCP 세션 | STP-9310 mcp |
| `oms_order_acks.detail` | 거부 사유 | STP-1200 order |
| `oms_order_acks.order_no` | 증권사 주문번호 | STP-1200 orders, STP-1200 order, STP-1200 lines, STP-5101 lines |
| `oms_order_acks.outcome` | 결과 | STP-1200 order |
| `oms_orders.client_id` | 내부 주문번호 | STP-1200 orders, STP-1200 lines, STP-1220 progress, STP-1220 fills, STP-1220 unallocated |
| `oms_orders.created_at` | 생성 시각 | STP-1200 orders |
| `oms_orders.limit_price` | 지정가 | STP-1200 order, STP-1300 조회조건 |
| `oms_orders.qty` | 주문수량 | STP-1200 orders, STP-1300 조회조건 |
| `oms_orders.side` | 매매구분 | STP-1120 plan, STP-1200 orders, STP-1300 조회조건, STP-1310 조회조건, STP-3400 settlements, STP-8200 fills, STP-8300 lines, STP-9100 plan |
| `oms_orders.symbol` | 종목코드 | STP-1200 orders |
| `oms_orders.trade_date` | 주문일 | STP-1200 조회조건 |
| `order_approvals.actor` | 처리한 사람 | STP-5101 history |
| `order_approvals.at` | 처리 시각 | STP-5101 history |
| `order_approvals.reason` | 사유 | STP-5100 requests 버튼 reject, STP-5100 requests 버튼 cancel, STP-5101 history |
| `order_approvals.self_approved` | 셀프 승인 | STP-1220 head, STP-5101 history |
| `order_request_allocations.qty` | 배분 수량 | STP-1220 progress |
| `order_request_lines.limit_price` | 지정가 | STP-1210 lines, STP-1230 lines, STP-5101 lines |
| `order_request_lines.line_no` | 줄 번호 | STP-1200 lines, STP-1220 req_fills, STP-5100 lines, STP-5101 lines |
| `order_request_lines.qty` | 수량 | STP-1200 lines, STP-1210 lines, STP-1230 lines, STP-5100 lines, STP-5101 lines |
| `order_request_lines.side` | 매매 구분 | STP-1200 lines, STP-1210 lines, STP-1220 progress, STP-1220 req_fills, STP-1220 fills, STP-1220 fixes, STP-1230 lines, STP-5100 requests, STP-5100 lines, STP-5100 books, STP-5101 lines |
| `order_request_lines.symbol` | 종목코드 | STP-1200 lines, STP-1210 lines, STP-1230 lines, STP-5100 requests, STP-5100 lines, STP-5100 books, STP-5101 lines |
| `order_requests.created_by` | 작성자 | STP-1220 requests, STP-5100 requests |
| `order_requests.order_type` | 주문 유형 | STP-1200 order, STP-1210 lines, STP-1220 requests, STP-1230 lines, STP-5100 requests, STP-5101 head |
| `order_requests.trade_date` | 주문일 | STP-5100 requests, STP-5100 조회조건 |
| `order_requests_v.approved_by` | 승인자 | STP-5100 requests |
| `order_requests_v.last_reason` | 마지막 사유 | STP-5100 requests |
| `order_requests_v.line_count` | 줄 수 | STP-5100 requests, STP-5101 head |
| `order_requests_v.status` | 상태 | STP-1210 lines, STP-1220 requests, STP-1230 lines, STP-1320 members, STP-5100 requests, STP-5100 조회조건, STP-5101 head |
| `order_sends.line_no` | 줄 번호 | STP-5101 history |
| `order_sends.outcome` | 전송 결과 | STP-5100 lines, STP-5101 lines |
| `position_ledger.cost_delta` | 장부금액 증감 | STP-3100 positions, STP-3301 moves |
| `position_ledger.event_seq` | 원장 이벤트 순번 | STP-3301 moves |
| `position_ledger.exec_id` | 체결 ID | STP-1200 fills |
| `position_ledger.qty_delta` | 수량 증감 | STP-3100 positions, STP-3301 moves |
| `position_ledger.realized_pnl` | 실현손익 | STP-3100 positions, STP-3301 moves |
| `position_ledger.symbol` | 종목코드 | STP-3100 positions |
| `position_ledger.trade_date` | 매매일 | STP-3100 positions, STP-3301 moves |
| `positions_v.book_cost` | 장부금액 | STP-1100 holdings |
| `positions_v.qty` | 보유수량 | STP-1100 holdings, STP-1300 symbols |
| `rebalance_runs.base_date` | 기준일 | STP-1120 runs |
| `rebalance_runs.created_at` | 기록 시각 | STP-1120 runs |
| `rebalance_runs.drift_pct` | 괴리 | STP-1120 runs |
| `rebalance_runs.kind` | 구분 | STP-1120 runs |
| `rebalance_runs.lines` | 주문 줄 수 | STP-1120 runs |
| `rebalance_runs.note` | 비고 | STP-1120 runs |
| `rebalance_runs.request_no` | 요청 번호 | STP-1120 runs |
| `rebalance_runs.run_by` | 실행자 | STP-1120 runs |
| `rebalance_runs.run_id` | 실행 번호 | STP-1120 runs |
| `rebalance_runs.scope` | 대상 | STP-1120 runs |
| `rebalance_runs.status` | 결과 | STP-1120 runs |
| `rebalance_runs.total_assets` | 총자산 | STP-1120 runs |
| `rebalance_runs.trade_date` | 주문일 | STP-1120 runs |
| `rebalance_schedules.created_at` | 기록 시각 | STP-1120 schedule |
| `rebalance_schedules.effective_from` | 적용 시작일 | STP-1120 schedule, STP-1120 schedule 버튼 set, STP-1120 schedule 버튼 False |
| `rebalance_schedules.frequency` | 주기 | STP-1120 schedule, STP-1120 schedule 버튼 set |
| `rebalance_schedules.month_day` | 매월 날짜 | STP-1120 schedule |
| `rebalance_schedules.reason` | 사유 | STP-1120 schedule, STP-1120 schedule 버튼 set, STP-1120 schedule 버튼 False |
| `rebalance_schedules.schedule_id` | 일정 번호 | STP-1120 schedule |
| `rebalance_schedules.scope` | 대상 | STP-1120 schedule, STP-1120 schedule 버튼 set |
| `rebalance_schedules.set_by` | 정한 사람 | STP-1120 schedule |
| `recon_results.broker_value` | 증권사 값 | STP-2100 results |
| `recon_results.cause_code` | 원인 코드 | STP-2100 results, STP-2100 results 버튼 resolve |
| `recon_results.date` | 기준일 | STP-2100 days |
| `recon_results.diff` | 차이 | STP-2100 results |
| `recon_results.id` | 행 번호 | STP-2100 results, STP-2100 results 버튼 resolve |
| `recon_results.internal_value` | 내부(원장) 값 | STP-2100 results |
| `recon_results.item` | 대사 항목 | STP-2100 results |
| `recon_results.key` | 항목 키 | STP-2100 results |
| `recon_results.note` | 판단 메모 | STP-2100 results 버튼 resolve |
| `recon_results.status` | 상태 | STP-2100 results |
| `related_holdings.company_id` | 법인 ID | STP-5400 related, STP-5400 related 버튼 related |
| `related_holdings.effective_from` | 적용시작일 | STP-5400 related, STP-5400 related 버튼 related |
| `related_holdings.holder` | 관계자 | STP-5400 related, STP-5400 related 버튼 related |
| `related_holdings.qty` | 보유 수량 | STP-5400 related, STP-5400 related 버튼 related |
| `related_holdings.reason` | 사유 | STP-5400 related, STP-5400 related 버튼 related |
| `related_holdings.set_by` | 입력한 사람 | STP-5400 related |
| `related_holdings.symbol` | 종목코드 | STP-5400 related, STP-5400 related 버튼 related |
| `role_screens.access` | 화면 권한 | STP-5200 screens_of, STP-5200 role_screens, STP-5200 role_screens 버튼 set |
| `role_screens.changed_by` | 바꾼 사람 | STP-5200 role_screens |
| `role_screens.created_at` | 기록 시각 | STP-5200 role_screens |
| `role_screens.reason` | 사유 | STP-5200 role_screens 버튼 set |
| `role_screens.role_id` | 권한 그룹 ID | STP-5200 role_screens 버튼 set |
| `role_screens.screen_id` | 화면번호 | STP-5200 screens_of, STP-5200 role_screens |
| `saved_baskets.name` | 바스켓 이름 | STP-1310 plan 버튼 save, STP-1310 plan 버튼 resave |
| `saved_baskets.note` | 메모 | STP-1310 plan 버튼 save, STP-1310 plan 버튼 resave |
| `screen_role_versions.description` | 설명 | STP-5200 roles, STP-5200 roles 버튼 add, STP-5200 roles 버튼 edit |
| `screen_role_versions.in_use` | 사용 여부 | STP-5200 roles, STP-5200 roles 버튼 edit, STP-5200 member_roles |
| `screen_role_versions.name` | 권한 그룹명 | STP-5200 user_roles, STP-5200 roles, STP-5200 roles 버튼 add, STP-5200 roles 버튼 edit, STP-5200 member_roles |
| `screen_role_versions.reason` | 사유 | STP-5200 roles 버튼 edit, STP-5200 roles 버튼 stop |
| `screen_roles.role_id` | 권한 그룹 ID | STP-5200 roles, STP-5200 roles 버튼 add, STP-5200 roles 버튼 edit, STP-5200 roles 버튼 stop, STP-5200 member_roles |
| `strategies.account_id` | 계좌 ID | STP-9200 block_users |
| `strategies.created_at` | 만든 시각 | STP-8100 strategies |
| `strategies.created_by` | 만든 사람 | STP-8100 strategies |
| `strategies.name` | 전략명 | STP-8100 strategies, STP-8100 strategies 버튼 add, STP-8200 runs, STP-8300 signals, STP-8300 orders, STP-9200 block_users, STP-9200 links, STP-9300 mandates |
| `strategies.strategy_id` | 전략 ID | STP-8100 strategies, STP-8100 strategies 버튼 add, STP-8100 strategies 버튼 version, STP-8100 strategies 버튼 translate, STP-8300 signals, STP-8300 signals 버튼 request, STP-9200 block_users, STP-9400 check_rows |
| `strategy_backtests.capital` | 시작 금액 | STP-8200 runs, STP-8200 runs 버튼 add |
| `strategy_backtests.date_from` | 시작일 | STP-8200 runs, STP-8200 runs 버튼 add |
| `strategy_backtests.date_to` | 종료일 | STP-8200 runs, STP-8200 runs 버튼 add |
| `strategy_backtests.run_at` | 실행 시각 | STP-8200 runs |
| `strategy_backtests.run_by` | 실행자 | STP-8200 runs |
| `strategy_backtests.run_id` | 실험 ID | STP-8200 runs |
| `strategy_backtests.strategy_id` | 전략 ID | STP-8200 runs, STP-8200 runs 버튼 add |
| `strategy_backtests.version` | 버전 | STP-8200 runs 버튼 add |
| `strategy_events.acted_at` | 처리 시각 | STP-8100 events |
| `strategy_events.acted_by` | 처리자 | STP-8100 events |
| `strategy_events.action` | 처리 | STP-8100 events |
| `strategy_events.reason` | 사유 | STP-8100 versions 버튼 approve, STP-8100 versions 버튼 reject, STP-8100 versions 버튼 stop, STP-8100 events |
| `strategy_mandate_events.acted_at` | 처리 시각 | STP-9300 mandate_history |
| `strategy_mandate_events.acted_by` | 처리자 | STP-9300 mandate_history |
| `strategy_mandate_events.reason` | 사유 | STP-9300 mandates 버튼 approve, STP-9300 mandates 버튼 reject, STP-9300 mandates 버튼 revoke, STP-9300 mandate_history |
| `strategy_mandates.daily_orders` | 하루 주문 줄 한도 | STP-9300 mandates, STP-9300 mandates 버튼 add |
| `strategy_mandates.daily_value` | 하루 주문금액 한도 | STP-9300 mandates, STP-9300 mandates 버튼 add |
| `strategy_mandates.mandate_id` | 위임 ID | STP-9300 mandates, STP-9300 mandates 버튼 approve, STP-9300 mandates 버튼 reject, STP-9300 mandates 버튼 revoke |
| `strategy_mandates.note` | 메모 | STP-9300 mandates, STP-9300 mandates 버튼 add |
| `strategy_mandates.requested_at` | 요청 시각 | STP-9300 mandates |
| `strategy_mandates.requested_by` | 요청자 | STP-9300 mandates |
| `strategy_mandates.strategy_id` | 전략 ID | STP-9300 mandates, STP-9300 mandates 버튼 add |
| `strategy_mandates.valid_from` | 시작일 | STP-9300 mandates, STP-9300 mandates 버튼 add |
| `strategy_mandates.valid_to` | 종료일 | STP-9300 mandates, STP-9300 mandates 버튼 add |
| `strategy_orders.created_at` | 기록 시각 | STP-8300 orders |
| `strategy_orders.signal_date` | 신호일 | STP-8300 orders |
| `strategy_orders.strategy_id` | 전략 ID | STP-8300 orders |
| `strategy_orders.trade_date` | 주문일 | STP-8300 orders |
| `strategy_versions.kind` | 전략 종류 | STP-8100 strategies 버튼 version |
| `strategy_versions.note` | 바뀐 점 | STP-8100 strategies 버튼 version, STP-8100 versions |
| `strategy_versions.source_text` | 원문 | STP-8100 strategies 버튼 version, STP-8100 strategies 버튼 translate, STP-8100 versions |
| `strategy_versions.strategy_id` | 전략 ID | STP-8100 versions, STP-8100 versions 버튼 request, STP-8100 versions 버튼 approve, STP-8100 versions 버튼 reject, STP-8100 versions 버튼 stop |
| `strategy_versions.version` | 버전 | STP-8100 versions, STP-8100 versions 버튼 request, STP-8100 versions 버튼 approve, STP-8100 versions 버튼 reject, STP-8100 versions 버튼 stop |
| `strategy_versions.written_at` | 작성 시각 | STP-8100 versions |
| `strategy_versions.written_by` | 작성자 | STP-8100 versions |
| `term_holdings_v.closed_on` | 끝난 날 | STP-1280 contracts |
| `term_holdings_v.holding_id` | 계약번호 | STP-1280 contracts, STP-1280 contracts 버튼 rate, STP-1280 contracts 버튼 redeem, STP-1280 contracts 버튼 price, STP-1280 contracts 버튼 fund_redeem |
| `term_holdings_v.opened_on` | 가입일 | STP-1280 contracts |
| `term_holdings_v.units` | 남은 좌수 | STP-1280 contracts |
| `term_position_ledger.accrued_delta` | 미수수익 증감 | STP-1280 moves |
| `term_position_ledger.date` | 일자 | STP-1280 moves |
| `term_position_ledger.interest` | 이자수익 | STP-1280 moves |
| `term_position_ledger.kind` | 변동 유형 | STP-1280 moves |
| `term_position_ledger.principal_delta` | 원금 증감 | STP-1280 moves |
| `term_position_ledger.tax` | 원천징수세액 | STP-1280 moves |
| `term_position_ledger.units_delta` | 좌수 증감 | STP-1280 moves |
| `term_position_ledger.valuation_delta` | 평가조정 증감 | STP-1280 moves |
| `term_products.asset_type` | 상품 유형 | STP-1280 contracts, STP-1280 products, STP-1280 products 버튼 add, STP-1280 조회조건 |
| `term_products.created_at` | 등록 시각 | STP-1280 products |
| `term_products.created_by` | 등록자 | STP-1280 products |
| `term_products.name` | 상품명 | STP-1280 contracts, STP-1280 products, STP-1280 products 버튼 add |
| `term_products.product_id` | 상품 ID | STP-1280 contracts 버튼 place, STP-1280 products |
| `trading_accounts.account_id` | 계좌 ID | STP-0200 items, STP-0200 rules, STP-1320 plan, STP-1400 units, STP-3400 account, STP-4400 accounts, STP-4400 accounts 버튼 add, STP-4400 accounts 버튼 status, STP-4400 accounts 버튼 allocation, STP-4400 accounts 버튼 close, STP-4410 books, STP-4420 all_accounts, STP-4420 mapped_accounts, STP-4420 accounts, STP-4420 all_books, STP-4420 all_books 버튼 add, STP-4420 mapped_books |
| `trading_accounts.account_type` | 계좌 유형 | STP-4400 accounts |
| `trading_accounts.alias` | 계좌 별칭 | STP-3400 account, STP-4400 accounts, STP-4400 accounts 버튼 add, STP-4410 books, STP-5300 accounts, STP-5300 mapping |
| `trading_accounts.broker` | 증권사 | STP-4400 accounts |
| `trading_accounts.company_id` | 법인 ID | STP-4400 accounts 버튼 add, STP-5300 mapping |
| `trading_accounts.credential_ref` | 인증정보 참조 | STP-4400 accounts 버튼 add |
| `trading_accounts.env` | 환경 | STP-4400 accounts |
| `trading_accounts.opened_on` | 개설일 | STP-4400 accounts |
| `unallocated_executions.exec_id` | 체결 ID | STP-1220 unallocated, STP-1220 unallocated 버튼 assign |
| `unallocated_executions.qty` | 체결 수량 | STP-1220 unallocated |
| `unallocated_executions.side` | 매매구분 | STP-1220 unallocated |
| `unallocated_executions.symbol` | 종목코드 | STP-1220 unallocated |
| `user_rights.account_id` | 계좌 ID | STP-5200 rights, STP-5200 rights 버튼 grant, STP-5200 rights 버튼 revoke |
| `user_rights.created_at` | 기록 시각 | STP-5200 rights |
| `user_rights.effective_from` | 적용 시작일 | STP-5200 rights, STP-5200 rights 버튼 grant, STP-5200 rights 버튼 revoke |
| `user_rights.granted_by` | 부여·회수한 사람 | STP-5200 rights |
| `user_rights.max_order_value` | 1건 승인 한도 | STP-5200 rights, STP-5200 rights 버튼 grant |
| `user_rights.reason` | 사유 | STP-5200 rights, STP-5200 rights 버튼 grant, STP-5200 rights 버튼 revoke |
| `user_rights.right_code` | 권한 | STP-5200 rights, STP-5200 rights 버튼 grant, STP-5200 rights 버튼 revoke |
| `user_rights.right_row_id` | 권한 행 번호 | STP-5200 rights |
| `user_rights.self_approve` | 셀프 승인 허용 | STP-5200 rights, STP-5200 rights 버튼 grant |
| `user_rights.user_id` | 사용자 ID | STP-5200 rights 버튼 grant, STP-5200 rights 버튼 revoke |
| `user_roles.changed_by` | 바꾼 사람 | STP-5200 user_roles, STP-5200 members |
| `user_roles.created_at` | 기록 시각 | STP-5200 user_roles, STP-5200 members |
| `user_roles.reason` | 사유 | STP-5200 user_roles |
| `user_roles.role_id` | 권한 그룹 ID | STP-5200 user_roles |
| `user_roles.row_id` | 행 번호 | STP-5200 user_roles |
| `user_roles.user_id` | 사용자 ID | STP-5200 members |
| `valuation_price_decisions.decided_by` | 판정한 사람 | STP-2310 prices |
| `valuation_price_decisions.reason` | 사유 | STP-2310 prices, STP-2310 prices 버튼 accept, STP-2310 prices 버튼 reject |
| `valuation_prices.base_date` | 기준일 | STP-2310 prices, STP-2310 prices 버튼 add, STP-2310 prices 버튼 carry |
| `valuation_prices.fv_level` | 공정가치 서열 | STP-2310 prices |
| `valuation_prices.note` | 비고 | STP-2310 prices, STP-2310 prices 버튼 add |
| `valuation_prices.price` | 가격 | STP-2310 prices, STP-2310 prices 버튼 add |
| `valuation_prices.price_id` | 가격 번호 | STP-2310 prices, STP-2310 prices 버튼 accept, STP-2310 prices 버튼 reject |
| `valuation_prices.price_type` | 가격 유형 | STP-2310 prices, STP-2310 prices 버튼 add |
| `valuation_prices.received_at` | 받은 시각 | STP-2310 prices |
| `valuation_prices.received_by` | 받은 사람 | STP-2310 prices |
| `valuation_prices.source` | 출처 | STP-2310 prices |
| `valuation_prices.symbol` | 종목번호 | STP-2310 prices, STP-2310 prices 버튼 add, STP-2310 prices 버튼 carry, STP-2310 조회조건 |
| `valuation_prices_v.status` | 상태 | STP-2310 prices, STP-2310 조회조건 |
