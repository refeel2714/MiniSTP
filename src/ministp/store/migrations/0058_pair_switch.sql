-- title: 전략 번역 써 보기: 페어 전환 명세(PAIR_SWITCH)
-- erd: 2.58
-- changes-data: common_codes
--
-- ERD v2.57 -> v2.58 (스펙 R-166 v1.125, 12/21 사용자 결정 'LLM 전략 결정 5개 추천대로, 써 보며 고치기'). 명세 1차 범위의
-- 가격 지표로 페어 전환을 더한다: 두 종목 종가 비율이 최근 N영업일 평균에서 기준 % 넘게 벌어지면 비싼 쪽 보유분을 팔고
-- 싼 쪽을 정한 몫까지 산다(공매도 없음). 표는 늘지 않고, 전략 버전의 종류 CHECK를 넓히고 공통코드 둘(전략 종류 페어 전환,
-- 전략 상태 블록 대기)을 더한다. 블록 대기 상태는 블록 요청서에서 계산하므로 표가 필요 없다. 기존 행은 바뀌지 않는다.

alter table strategy_versions drop constraint if exists strategy_versions_kind_check;
alter table strategy_versions add constraint strategy_versions_kind_check
    check (kind in ('MAX_WEIGHT', 'TARGET_WEIGHTS', 'PAIR_SWITCH'));
comment on column strategy_versions.kind is '전략 종류 (MAX_WEIGHT 최대 편입 / TARGET_WEIGHTS 목표 비중 / PAIR_SWITCH 페어 전환)';

insert into common_codes (group_id, code, name, description, sort_order) values
    ('STRATEGY_STATUS', 'WAITING', '블록 대기', '버전이 아직 없고, 번역이 블록이 없어 멈춰 블록 요청서를 기다리는 전략 (R-166)', 7),
    ('STRATEGY_KIND', 'PAIR_SWITCH', '페어 전환', '두 종목 종가 비율이 최근 N영업일 평균에서 기준 % 넘게 벌어지면 비싼 쪽 보유분을 팔고 싼 쪽을 페어 몫(총자산 %)까지 다음 영업일 시가에 사요. 공매도 없음 (R-166)', 3);
