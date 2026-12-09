# 증권사 비용 관측

공식 잔고조회 output2의 thdt_tlex_amt(금일제비용금액), thdt_buy_amt,
thdt_sll_amt를 읽어 비공개 DB meta에 날짜별 최신 관측을 저장한다.
Decimal로 원문 금액을 검증하며, 누락/비정상은 0원으로 바꾸지 않는다.
이는 당일 누적 합계이므로 조회 횟수만큼 더하지 않는다.
계좌 평가금액 변화로 계산하는 계좌 손익에서 다시 차감하지 않는다.
거래별 추정 순손익과 증권사 비용 관측은 별도 항목이다.

당일 합계만으로 매수/매도 수수료율, 세율, 종목별 비용을 역산해 확정하지 않는다.
장중 관측은 최종 결제 검증이 아니다. 계좌별 요율/정산자료 대사 전에는
broker_rates_verified를 true로 바꾸지 않고 보수적 진입 가정을 유지한다.
공식 기간별 손익 예제의 실전 TR_ID를 모의 서버용으로 추측하거나 실전 계좌로 전환하지 않는다.

근거:
https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/inquire_balance/chk_inquire_balance.py
https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/inquire_period_trade_profit/inquire_period_trade_profit.py


주문별 대사:
`contest_audit.py --cost-evidence <private-json>`은 정규화된 자료의 구조를 대조한다.
JSON은 DB에 연결된 동일 account_scope와 orders 배열을 포함해야 한다.
각 행은 trade_date, odno, code, side, filled_qty, filled_amount, commission, tax를 갖는다.
수수료/세금은 금액이며 요율이 아니다. 부분체결은 주문·날짜·종목·방향별 합계와 대조한다.
계좌 불일치, 중복 비용행, 수량/금액 불일치, 누락 비용은 매칭 실패다.
가져온 자료가 맞아 보인다는 이유만으로 증권사 원본이나 최종 정산이 인증됐다고 간주하지 않는다.
실제 원본이 없는 기본 자동 감사에서는 미확인 주문 수를 표시한다. 거래 DB를 수정하지 않는다.
원본 자료 및 정규화 JSON은 비공개로만 보관하고 공개 저장소/로그에 올리지 않는다.

일별 교차 대사:
주문별 비용 자료가 해당 날짜의 모든 체결을 덮는 경우에만 같은 날짜의
증권사 관측 매수대금·매도대금·총비용과 비교한다. 일별 합계를 주문에 배분하지 않는다.
일별 관측의 누락, 중복, 비정상 금액, 대금 불일치, 비용 불일치를 별도로 표시한다.
동일 날짜라도 조회 시점이 다를 수 있으므로 불일치는 시점·범위·원본 확인 대상이다.
관측 합계 일치는 최종 정산이나 자료 출처 인증, 실제 수수료율 확정이 아니다.

2026-12-08 공식 자료 재확인:
공식 legacy 지원 목록에서 모의 일별 주문체결·잔고는 지원 표시가 있으나
기간별 손익에는 모의 지원 표시가 없다. 현행 기간별 예제도 실전 TR인
TTTC8715R/TTTC8708R을 사용하고 HTS 0856의 종목별/일별 집계를 설명한다.
이 자료만으로 모의 주문별 확정 비용 경로가 지원된다고 판단하지 않는다.
지원 표시가 없다는 사실은 모든 다른 경로의 부재를 증명하지도 않는다.

https://github.com/koreainvestment/open-trading-api/blob/main/legacy/README.md
https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/inquire_period_profit/inquire_period_profit.py

가져온 비용의 날짜·주문번호가 같지만 종목 또는 방향이 충돌하면 해당
주문은 추가 증권사 식별정보 확인 전까지 매칭에서 제외한다. 다른 날짜의
주문번호 재사용 및 같은 주문의 정상 부분체결은 별도로 처리한다.
수수료·세금도 누락·음수·비유한 값을 허용하지 않으며 숫자 확장은 기술적
한도 안에서 검증한다. 이는 수수료율을 추정하거나 원본을 인증하는 기능이 아니다.

2026-12-09 추가 확인 및 입력 검증:
공식 기간별매매손익 예제의 출력에는 fee/tl_tax와 매수·매도 수수료·세금
합계 필드가 있다. 그러나 문서는 HTS [0856]의 종목별 조회를 설명하며,
출력 예제의 열 목록만으로 주문번호별 확정 비용이나 모의계좌 지원을
확인할 수 없다. 해당 합계를 개별 주문 비용으로 변환하지 않는다.

자료 확보 시에는 동일 모의계좌의 증권사 원본에서 거래일·주문번호·종목·방향,
체결 수량·대금, 수수료·세금 금액, 자료의 조회 범위와 정산 상태를 확인해야 한다.
주문번호가 없는 종목별·일별 자료는 참고 교차검증용이며 주문별 대사의 대체 자료가 아니다.
모의계좌에서 원본을 제공하는 메뉴/API는 현재 확인되지 않았으므로 경로를 추측하지 않는다.

입력에 계좌·통화가 명시되면 문서·체결·일별 관측의 동일 범위인지 검사한다.
비정상 수량·가격이나 중복 체결 ID가 있으면 남은 정상 행만으로 전체 일치를
판정하지 않는다. 원장·대회 기록을 삭제하거나 실제 비용을 0원으로 보충하지 않는다.

[공식 기간별 손익 설명](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/inquire_period_trade_profit/inquire_period_trade_profit.py)
[공식 출력 필드 예제](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/inquire_period_trade_profit/chk_inquire_period_trade_profit.py)

2026-12-09 사용자 확인:
HTS [7451] 계좌별 거래내역 조회를 모의투자 접속에서 실행하면
"모의투자에서는 해당 업무가 제공되지 않습니다"가 표시된다. 따라서 이 화면은
모의 대회 계좌의 주문별 비용 원본 경로가 아니다. 일별주문체결 엑셀에는 비용 열이 없고,
모의 주문상세 응답에는 일별 추정 합계만 있다. 다른 모의 경로가 증권사에서 확인되기
전까지 주문별 비용 대사 항목은 미검증으로 유지하며, 일별 합계를 배분하거나
보수적 가정을 확정 비용으로 기록하지 않는다. 실전 전환 후 소액 거래의 증권사 원본으로
검증해야 할 수 있다.
