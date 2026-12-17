-- title: ETN과 리츠: ETN 상품 유형 사용, 리츠·증권투자회사·선박투자회사·인프라를 주식으로
-- erd: 2.55
-- changes-data: asset_types, asset_rules
--
-- ERD v2.54 -> v2.55 (스펙 R-163 v1.122, 12/17 도입 순서 2단계). 표는 늘지 않는다. 상품 유형 ETN을 사용으로 바꾸고
-- 거래 규칙 한 행(1주 단위, 가격 1주당, T+2)을 더한다. 주식(STOCK)의 종목 마스터 증권그룹에 리츠(RT)·증권투자회사(MF)·
-- 선박투자회사(SC)·인프라투융자회사(IF)를 더한다. 기존 종목·원장 행은 그대로이고, 적용 뒤에는 그 종목들을
-- 마스터에서 주문·등록할 수 있다.

update asset_types set in_use = true where asset_type = 'ETN';
update asset_types set master_groups = '{ST,RT,MF,SC,IF}' where asset_type = 'STOCK';

insert into asset_rules (asset_type, effective_from, qty_unit, price_base, settle_days, qty_name, note) values
    ('ETN', '1900-01-01', 1, 1, 2, '주식 수', 'ETN: 1주 단위, T+2 결제 (R-163)');
