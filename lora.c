#include "lora.h"
#include "main.h"
#include "usb_utils.h" // Чтобы выводить логи конфигурации на ПК
#include <string.h>
#include <stdio.h>
#include "flash.h"
#include "power_monitor.h"

extern UART_HandleTypeDef huart1;
extern uint8_t usb_current_state;
// --- Выделение памяти под буфер ответов LoRa (128 байт) ---
static char lora_rx_buffer[LORA_RX_BUFFER_SIZE];
static volatile uint32_t lora_rx_idx = 0;
static volatile uint8_t lora_rx_ready_flag = 0;
static volatile uint8_t lora_rx_send_flag = 0;
static uint8_t ch_idx = 0;

static uint32_t port_delay_timer = 0;

// Тот самый простой инкрементируемый номер порта (от 1 до 223)
static uint8_t scan_port_idx = 1;
uint8_t is_scan_active = 0; // Флаг: идет ли сейчас сканирование портов

// Флаг готовности сети LoRaWAN: 0 - не подключен, 1 - подключен (JoinOk получен)
volatile uint8_t lora_network_ready = 0;

void LoRa_Reset(void)
{
    HAL_GPIO_WritePin(LORA_RESET_GPIO_Port, LORA_RESET_Pin, GPIO_PIN_RESET);
    HAL_Delay(100);
    HAL_GPIO_WritePin(LORA_RESET_GPIO_Port, LORA_RESET_Pin, GPIO_PIN_SET);
    HAL_Delay(1000);
}

void LoRa_Init_(void)
{
    HAL_GPIO_WritePin(LORA_BOOT_GPIO_Port, LORA_BOOT_Pin, GPIO_PIN_RESET);
    LoRa_Reset();
    LoRa_RxBuffer_Clear();
}
void LoRa_Init(void)
{
    GPIO_InitTypeDef GPIO_InitStruct = {0};

    __HAL_RCC_GPIOA_CLK_ENABLE();
    __HAL_RCC_GPIOB_CLK_ENABLE();

    // Начальные безопасные уровни: BOOT = 0 (рабочий режим), RESET = 1 (не в сбросе)
    HAL_GPIO_WritePin(LORA_BOOT_GPIO_Port, LORA_BOOT_Pin, GPIO_PIN_RESET);
    HAL_GPIO_WritePin(LORA_RESET_GPIO_Port, LORA_RESET_Pin, GPIO_PIN_SET);

    GPIO_InitStruct.Mode = GPIO_MODE_OUTPUT_PP;
    GPIO_InitStruct.Pull = GPIO_NOPULL;
    GPIO_InitStruct.Speed = GPIO_SPEED_FREQ_LOW;

    GPIO_InitStruct.Pin = LORA_RESET_Pin;
    HAL_GPIO_Init(LORA_RESET_GPIO_Port, &GPIO_InitStruct);

    GPIO_InitStruct.Pin = LORA_BOOT_Pin;
    HAL_GPIO_Init(LORA_BOOT_GPIO_Port, &GPIO_InitStruct);

    LoRa_Reset();
}
/**
  * @brief  Универсальная функция отправки команды в AcSiP S76S (без переносов строк)
  */
void LoRa_SendCmd(char* cmd)
{
	USB_SendMessage(1, cmd);
    HAL_UART_Transmit(&huart1, (uint8_t*)cmd, strlen(cmd), 200);

#if defined(LORA_MODULE_RAK811)
    HAL_UART_Transmit(&huart1, (uint8_t*)"\r\n", 2, 50);
#endif
}

/**
  * @brief  Проверка связи (Запрос версии прошивки)
  */
void LoRa_CheckConnection(void)
{
    LoRa_SendCmd("sys get_ver"); // Чистая команда, модуль поймет её по паузе в линии
}

/**
  * @brief  Пример: Настройка ключа DevEUI для LoRaWAN
  */
void LoRa_SetDevEUI(char* deveui)
{
    char buf[40];
    // Формируем чистую строку, например: "mac set_deveui 0011223344556677"
    sprintf(buf, "mac set_deveui %s", deveui);
    LoRa_SendCmd(buf);
}

// Очистка буфера перед приемом новой команды
void LoRa_RxBuffer_Clear(void)
{
    lora_rx_idx = 0;
    lora_rx_ready_flag = 0;
    memset(lora_rx_buffer, 0, LORA_RX_BUFFER_SIZE);
}

// Проверка: закончил ли модуль отправку строки
uint8_t LoRa_RxBuffer_CheckReady(void)
{
    return lora_rx_ready_flag;
}

// Получить указатель на накопленный буфер для чтения/вывода
char* LoRa_RxBuffer_GetBuffer(void)
{
    return lora_rx_buffer;
}

/**
  * @brief  Наполнение буфера "на лету" из прерывания UART
  */
void LoRa_Internal_FeedByte(uint8_t c)
{
    // Игнорируем символ возврата каретки, чтобы строка была чистой
    if (c == '\r') return;

    // Если прошлый ответ еще не обработан в main, новый пока не принимаем
    if (lora_rx_ready_flag == 1) return;

    // Если поймали конец строки от AcSiP
    if (c == '\n')
    {
        if (lora_rx_idx > 0) // Если в буфере что-то есть
        {
            lora_rx_buffer[lora_rx_idx] = '\0'; // Закрываем Си-строку нулем
            lora_rx_ready_flag = 1;             // Поднимаем флаг готовности
            lora_rx_send_flag = 1;
        }
    }
    else
    {
        // Дописываем байт в линейный массив, защищаясь от переполнения (оставляем 1 байт под '\0')
        if (lora_rx_idx < (LORA_RX_BUFFER_SIZE - 1))
        {
            lora_rx_buffer[lora_rx_idx++] = c;
        }
    }
}

void LoRa_SendBuf()
{
	//if (lora_rx_send_flag) {
		lora_rx_send_flag = 0;
		USB_StartMessage(3);
		USB_Buffer_AddString(lora_rx_buffer);
		USB_Buffer_Send();
	//}
}
extern TConfigure configure;

LoRa_Init_State_t init_state = LORA_INIT_IDLE;
static uint32_t state_timer = 0;


void LoRa_StartSettingsSave(void)
{
    if (usb_current_state == USB_STATE_CONNECTED) {
    	USB_SendMessage(0, "--- Запуск sip_save_keys (Текстовая структура) ---\r\n");
        //USB_Buffer_Send();
    }

    LoRa_RxBuffer_Clear();
    LoRa_Reset(); // Аппаратный сброс модуля

#if defined(LORA_MODULE_ACSIP_S76S)
    LoRa_SendCmd("sip get_ver");
    init_state = LORA_INIT_WAIT_RESET;
#elif defined(LORA_MODULE_RAK811)
    // Для RAK811 сразу ничего не шлем, даем ему 500 мс загрузиться после сброса
    // (первая команда "at+mode=0" уйдет из LoRa_ProcessSettingsSequence по таймеру 500 мс)
    init_state = LORA_INIT_WAIT_RESET;
#endif

    state_timer = HAL_GetTick();
    lora_network_ready = 0; // Сбрасываем флаг сети, так как перезагружаем модуль

    //init_state = LORA_INIT_WAIT_RESET;
}




uint8_t LoRa_ProcessSettingsSequence(void)
{
    if (init_state == LORA_INIT_IDLE || init_state == LORA_INIT_DONE || init_state == LORA_INIT_ERROR) {
        return 0;
    }

    uint32_t now = HAL_GetTick();

#if defined(LORA_MODULE_ACSIP_S76S)
    // Специфичный пинг для AcSiP после сброса
    if ((init_state == LORA_INIT_WAIT_FACTORY) && (now - state_timer >= 100))
    {
        LoRa_SendCmd("sip get_ver");
        state_timer = now;
        return 1;
    }
#endif

    // Защита по тайм-ауту (3 секунды на каждый шаг, кроме ожидания Join)
    if ((init_state != LORA_INIT_WAIT_ACCEPTED) && (now - state_timer >= 3000))
    {
        if (usb_current_state == USB_STATE_CONNECTED) {
            USB_StartMessage(2);
            USB_Buffer_AddRussianString("Ошибка: Тайм-аут модуля LoRa на шаге ");
            char st_num[8];
            sprintf(st_num, "%d\r\n", init_state);
            USB_Buffer_AddString(st_num);
            USB_Buffer_Send();
        }
        init_state = LORA_INIT_ERROR;
        return 1;
    }

    // Ждем флаг готовности буфера прерывания UART1 от LoRa
    if (LoRa_RxBuffer_CheckReady() == 0) {
        return 0;
    }

    char* answer = LoRa_RxBuffer_GetBuffer();
    LoRa_SendBuf();

#if defined(LORA_MODULE_ACSIP_S76S)
    // Фильтр префикса ">>" нужен только для AcSiP
    if (strstr(answer, ">>") == NULL) return 1;

    // Проверка успешного подключения к сети для AcSiP
    if (strstr(answer, "accepted") != NULL)
#elif defined(LORA_MODULE_RAK811)
    // Проверка успешного подключения к сети для RAK811 (по вашему скриншоту)
    if (strstr(answer, "at+recv=3,0,0") != NULL)
#endif
    {
        init_state = LORA_INIT_DONE;
        lora_network_ready = 1; // Сеть готова, сканер каналов разблокирован!
        is_scan_active = 1;

        if (usb_current_state == USB_STATE_CONNECTED) {
            //USB_StartMessage(3);
            //USB_Buffer_AddRussianString("Сеть LoRaWAN успешно найдена! Передача каналов разрешена.\r\n");
            //USB_Buffer_Send();
            LoRa_Channels_Reset();
        }
        return 1;
    }

    char cmd_buf[256]; // Буфер для сборки итоговой текстовой AT-команды

    switch (init_state)
    {
#if defined(LORA_MODULE_ACSIP_S76S)
        // ===================================================================
        // ВЕТКА 1: СТАРЫЙ МОДУЛЬ AcSiP S76S (Ваш код без единого изменения)
        // ===================================================================
        case LORA_INIT_WAIT_RESET:
            if (strstr(answer, "v") != NULL) {
                LoRa_SendCmd("sip factory_reset");
                init_state = LORA_INIT_WAIT_FACTORY;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_FACTORY:
            if (strstr(answer, "v") != NULL) {
                sprintf(cmd_buf, "mac set_appeui %.16s", (char*)configure.appeui);
                LoRa_SendCmd(cmd_buf);
                init_state = LORA_INIT_WAIT_APPEUI;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_APPEUI:
            if (strstr(answer, "Ok") != NULL) {
                sprintf(cmd_buf, "mac set_appkey %.32s", (char*)configure.appkey);
                LoRa_SendCmd(cmd_buf);
                init_state = LORA_INIT_WAIT_APPKEY;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_APPKEY:
            if (strstr(answer, "Ok") != NULL) {
                sprintf(cmd_buf, "mac set_deveui %.16s", (char*)configure.deveui);
                LoRa_SendCmd(cmd_buf);
                init_state = LORA_INIT_WAIT_DEVEUI;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_DEVEUI:
            if (strstr(answer, "Ok") != NULL) {
                ch_idx = 0;
                sprintf(cmd_buf, "mac set_ch_freq %d %08d", ch_idx, (int)configure.fv.fp[ch_idx].value);
                LoRa_SendCmd(cmd_buf);
                init_state = LORA_INIT_WAIT_CH_FREQ;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_CH_FREQ:
            if (strstr(answer, "Ok") != NULL) {
                if (!configure.fv.fp[ch_idx].join_on) {
                    sprintf(cmd_buf, "mac set_join_ch %d off", ch_idx);
                } else {
                    sprintf(cmd_buf, "mac set_join_ch %d on", ch_idx);
                }
                LoRa_SendCmd(cmd_buf);
                init_state = LORA_INIT_WAIT_JOIN_CH;
                state_timer = now;
            }
            else if (strstr(answer, "Error") != NULL) {
                init_state = LORA_INIT_ERROR;
            }
            break;

        case LORA_INIT_WAIT_JOIN_CH:
            if (strstr(answer, "Ok") != NULL) {
                ch_idx++;
                if (ch_idx < 3) {
                    sprintf(cmd_buf, "mac set_ch_freq %d %08d", ch_idx, (int)configure.fv.fp[ch_idx].value);
                    LoRa_SendCmd(cmd_buf);
                    init_state = LORA_INIT_WAIT_CH_FREQ;
                    state_timer = now;
                } else {
                    sprintf(cmd_buf, "mac set_rx2 %d %08d", 0, (int)configure.fv.rx2_fp.value);
                    LoRa_SendCmd(cmd_buf);
                    init_state = LORA_INIT_WAIT_RX2_FREQ;
                    state_timer = now;
                }
            }
            else if (strstr(answer, "Error") != NULL) {
                init_state = LORA_INIT_ERROR;
            }
            break;

        case LORA_INIT_WAIT_RX2_FREQ:
            if (strstr(answer, "Ok") != NULL) {
                LoRa_SendCmd("mac set_power 14");
                init_state = LORA_INIT_WAIT_POWER;
                state_timer = now;
            }
            else if (strstr(answer, "Error") != NULL) {
                init_state = LORA_INIT_ERROR;
            }
            break;

        case LORA_INIT_WAIT_POWER:
            if (strstr(answer, "Ok") != NULL) {
                LoRa_SendCmd("mac save");
                init_state = LORA_INIT_WAIT_SAVE;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_SAVE:
            if (strstr(answer, "Ok") != NULL) {
                LoRa_SendCmd("sip set_log debug");
                init_state = LORA_INIT_WAIT_SET_LOG;
                state_timer = now;
            }
            else if (strstr(answer, "Error") != NULL) {
                init_state = LORA_INIT_ERROR;
            }
            break;

        case LORA_INIT_WAIT_SET_LOG:
            // Дождались Ok на "sip set_log info" -> Шлем установку длительности пакета
            if (strstr(answer, "Ok") != NULL)
            {
                LoRa_SendCmd("mac set_dr 3");
                init_state = LORA_INIT_WAIT_DR;
                state_timer = now;
            }
            else if (strstr(answer, "Error") != NULL) {
                init_state = LORA_INIT_ERROR;
            }
            break;
        case LORA_INIT_WAIT_DR:
            // Дождались Ok на "sip set_dr" -> Шлем количество повторов
            if (strstr(answer, "Ok") != NULL)
            {
                LoRa_SendCmd("mac set_txretry 1");
                init_state = LORA_INIT_WAIT_TXRETRY;
                state_timer = now;
            }
            else if (strstr(answer, "Error") != NULL) {
                init_state = LORA_INIT_ERROR;
            }
            break;

        case LORA_INIT_WAIT_TXRETRY:
            // Дождались Ok на "mac set_txretry 3" -> Проверяем необходимость Класса С
            if (strstr(answer, "Ok") != NULL)
            {
                #ifdef NEED_SET_CLASS_C
                    LoRa_SendCmd("mac set_class C");
                    init_state = LORA_INIT_WAIT_CLASS_C;
                    state_timer = now;
                #else
                    // Если Класс C не нужен, сразу отправляем запрос на подключение OTAA
                    LoRa_SendCmd("mac join otaa");
                    init_state = LORA_INIT_WAIT_ACCEPTED;
                    state_timer = now;
                #endif
            }
            else if (strstr(answer, "Error") != NULL) {
                init_state = LORA_INIT_ERROR;
            }
            break;

        #ifdef NEED_SET_CLASS_C
        case LORA_INIT_WAIT_CLASS_C:
            // Дождались Ok на "mac set_class C" -> Шлем команду на подключение OTAA
            if (strstr(answer, "Ok") != NULL)
            {
                LoRa_RxBuffer_Clear();
                LoRa_SendCmd("mac join otaa");

                init_state = LORA_INIT_WAIT_JOIN_CMD;
                state_timer = now;
            }
            else if (strstr(answer, "Error") != NULL) {
                init_state = LORA_INIT_ERROR;
            }
            break;
        #endif

        case LORA_INIT_WAIT_JOIN_CMD:
            // Дождались Ok на саму команду запуска подключения "mac join otaa"
            if (strstr(answer, "Ok") != NULL)
            {
                if (usb_current_state == USB_STATE_CONNECTED) {
                	USB_StartMessage(0);
                    USB_Buffer_AddRussianString("Команда JOIN принята модулем. Ожидание сети...\r\n");
                    USB_Buffer_Send();
                }
                init_state = LORA_INIT_WAIT_ACCEPTED;       // Автомат успешно завершил всю процедуру настройки и запуска!
            }
            else if (strstr(answer, "Error") != NULL) {
                init_state = LORA_INIT_ERROR;
            }
            break;



#elif defined(LORA_MODULE_RAK811)
        // ===================================================================
        // ВЕТКА 2: НОВЫЙ МОДУЛЬ RAK811 v2.x (Точная копия с вашего скриншота)
        // ===================================================================
        case LORA_INIT_WAIT_RESET:
            // Как только модуль ответил после сброса (приветствие или OK), переводим в LoRaWAN
            LoRa_SendCmd("at+mode=0");
            init_state = LORA_INIT_WAIT_MODE;
            state_timer = now;
            break;

        case LORA_INIT_WAIT_MODE:
            if (strstr(answer, "OK") != NULL) {
                LoRa_SendCmd("at+reload");
                init_state = LORA_INIT_WAIT_RELOAD;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_RELOAD:
            if (strstr(answer, "OK") != NULL) {
                sprintf(cmd_buf, "at+set_config=rx2:0,%08d", (int)configure.fv.rx2_fp.value);
                LoRa_SendCmd(cmd_buf);
                init_state = LORA_INIT_WAIT_RX2;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_RX2:
            if (strstr(answer, "OK") != NULL) {
                LoRa_SendCmd("at+set_config=public_net:on");
                init_state = LORA_INIT_WAIT_PUBLIC_NET;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_PUBLIC_NET:
            if (strstr(answer, "OK") != NULL) {
                LoRa_SendCmd("at+set_config=duty:off");
                init_state = LORA_INIT_WAIT_DUTY;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_DUTY:
            if (strstr(answer, "OK") != NULL) {
                LoRa_SendCmd("at+set_config=adr:on");
                init_state = LORA_INIT_WAIT_ADR;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_ADR:
            if (strstr(answer, "OK") != NULL) {
                sprintf(cmd_buf, "at+set_config=app_key:%.32s", (char*)configure.appkey);
                LoRa_SendCmd(cmd_buf);
                init_state = LORA_INIT_WAIT_APPKEY;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_APPKEY:
            if (strstr(answer, "OK") != NULL) {
                sprintf(cmd_buf, "at+set_config=app_eui:%.16s", (char*)configure.appeui);
                LoRa_SendCmd(cmd_buf);
                init_state = LORA_INIT_WAIT_APPEUI;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_APPEUI:
            if (strstr(answer, "OK") != NULL) {
                sprintf(cmd_buf, "at+set_config=dev_eui:%.16s", (char*)configure.deveui);
                LoRa_SendCmd(cmd_buf);
                init_state = LORA_INIT_WAIT_DEVEUI;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_DEVEUI:
            if (strstr(answer, "OK") != NULL) {
                LoRa_SendCmd("at+recv_ex=1");
                init_state = LORA_INIT_WAIT_RECV_EX;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_RECV_EX:
            if (strstr(answer, "OK") != NULL) {
                LoRa_SendCmd("at+join=otaa");
                init_state = LORA_INIT_WAIT_JOIN_CMD;
                state_timer = now;
            }
            break;

        case LORA_INIT_WAIT_JOIN_CMD:
        	if (strstr(answer, "OK") != NULL) {
        		// Команда принята. Переходим в состояние ожидания "at+recv=3,0,0" (без таймаута 3 сек)
        		init_state = LORA_INIT_WAIT_ACCEPTED;
        		state_timer = now;
        	}
        	break;
#endif
        default:
        break;
    }
    return 1;
}

uint8_t LoRa_ProcessEmpty(void)
{
    // Ждем флаг готовности буфера прерывания UART1 от LoRa
    if (LoRa_RxBuffer_CheckReady() == 0) {
        return 0;
    }

    //char* answer =
    LoRa_RxBuffer_GetBuffer();
    LoRa_SendBuf();

    return 1;
}

uint8_t LoRa_IsJoined(void)
{
    LoRa_RxBuffer_Clear();
#if defined(LORA_MODULE_ACSIP_S76S)
    LoRa_SendCmd("mac get_join_status");
#elif defined(LORA_MODULE_RAK811)
    LoRa_SendCmd("at+abp_info");
#endif
    uint32_t t0 = HAL_GetTick();
    while (HAL_GetTick() - t0 < 500)
    {
        if (LoRa_RxBuffer_CheckReady())
        {
            char *ans = LoRa_RxBuffer_GetBuffer();
            uint8_t res = 2;
#if defined(LORA_MODULE_ACSIP_S76S)
            if (strstr(ans, "unjoined") != NULL) res = 0;
            else if (strstr(ans, "joined") != NULL) res = 1;
#elif defined(LORA_MODULE_RAK811)
            if (strstr(ans, "ERROR") != NULL) res = 0;
            else if (strstr(ans, "OK") != NULL)
            {
                res = (strstr(ans, "00000000") == NULL && strstr(ans, ",0,") == NULL) ? 1 : 0;
            }
#endif
            LoRa_RxBuffer_Clear();
            if (res != 2) return res;
        }
    }
    return 0;
}



uint8_t LoRa_ProcessTxRxSequence(void)
{
    if (init_state != LORA_INIT_DONE){
        return 0;
    }

    uint32_t now = HAL_GetTick();

    // Защита по тайм-ауту (3 секунды на каждый шаг, аналог wait_for_get_answer)
    if (0)//((init_state != LORA_INIT_WAIT_ACCEPTED) && (now - state_timer >= 3000))
    {
        if (usb_current_state == USB_STATE_CONNECTED) {
        	USB_StartMessage(2);
            USB_Buffer_AddRussianString("Ошибка: Тайм-аут модуля LoRa на шаге ");
            char st_num[8];
            sprintf(st_num, "%d\r\n", init_state);
            USB_Buffer_AddString(st_num);
            USB_Buffer_Send();
        }
        init_state = LORA_INIT_ERROR;
        return 1;
    }

	// Ждем флаг готовности буфера прерывания UART1 от LoRa
    if (LoRa_RxBuffer_CheckReady() == 0) {
        return 0;
    }

    char* answer = LoRa_RxBuffer_GetBuffer();
    LoRa_SendBuf();

    if (strstr(answer, ">>") == NULL) return 1;


    if (strstr(answer, "accepted") != NULL)
    {
    	init_state = LORA_INIT_DONE;
        // 1. Даем доступ переменной из lora.c
        lora_network_ready = 1; // Сеть готова, сканер каналов теперь разблокирован!
        is_scan_active = 1;
        // 2. Зажигаем светодиод HL2 на PB11 (Индикация успешной сети)
        //HAL_GPIO_WritePin(GPIOB, GPIO_PIN_11, GPIO_PIN_SET);

        if (usb_current_state == USB_STATE_CONNECTED) {
        	USB_StartMessage(3);
            USB_Buffer_AddRussianString("Сеть LoRaWAN успешно найдена! Передача каналов разрешена.\r\n");
            USB_Buffer_Send();
        }
        return 1;
    }

    if (strstr(answer, "tx_ok") != NULL)
    {
        if (usb_current_state == USB_STATE_CONNECTED) {
        	USB_StartMessage(3);
            USB_Buffer_AddRussianString("Отправка данных завершена!\r\n");
            USB_Buffer_Send();
        }
        return 1;
    }
    //char cmd_buf[64]; // Буфер для сборки итоговой текстовой AT-команды


    LoRa_Init_State_t current_state = init_state;

    switch (init_state)
    {
        case LORA_INIT_WAIT_RESET:
            // Шаг 1: Поймали версию модема после сброса (символ "v")
            if (strstr(answer, "v") != NULL)
            {
                LoRa_SendCmd("sip factory_reset");
                init_state = 3;
                state_timer = now;
            }
            break;


        default:
            break;
    }

    if(current_state == init_state){
    	USB_SendMessage(2, "Ошибка передачи!");
    }

    return 1;
}

#include "lora.h"
#include "i2c_sensor.h" // Для чтения SHT30
#include <stdio.h>
#include <string.h>

//#define LORA_MAX_CHANNELS 16
// Подключаем ваш глобальный массив каналов из прошивки
// Убедитесь, что в main.c объявлено что-то вроде: TChannel channels[LORA_MAX_CHANNELS];
//extern TChannel channels[LORA_MAX_CHANNELS];

// Массив таймеров для отслеживания интервала (intv) каждого канала отдельно
static uint32_t channel_timers[MAX_CHANNEL_NUMBER + 16] = {0};

/**
  * @brief  ФУНКЦИЯ СКАНЕР: Проверяет интервалы каналов и отправляет данные в LoRaWAN.
  *         Вызывать этот диспетчер нужно непрерывно в главном цикле while(1).
  */

uint8_t lora_port = 0;


// Внутренний таймер для контроля общего периода отправки всей пачки каналов.
// Теперь мы проверяем интервал по базовому (например, нулевому) каналу или по глобальному таймеру.
static uint32_t global_payload_timer = 0;

/**
  * @brief  ГРУППОВОЙ СКАНЕР: Собирает данные нескольких каналов для одного порта в один пакет.
  *         Формат пакета: [ID канала (1 байт)][Данные (4 байта)]...
  */


#define CH_UP (256-MAX_CHANNEL_NUMBER-16)
static uint8_t ConvertCh(uint8_t i){
	return((i < MAX_CHANNEL_NUMBER) ? i : (CH_UP + i));
}

void LoRa_Channels_Reset()
{
    uint32_t now = HAL_GetTick();
    global_payload_timer = now;
    scan_port_idx = 1;      // Сбрасываемся на 1-й порт
    is_scan_active = 1;     // Запускаем плавный перебор портов
    port_delay_timer = now - 5000; // Разрешаем немедленный старт
}



#include "lora.h"
#include "i2c_sensor.h"
#include "power_monitor.h"
#include "usb_utils.h"
#include <stdio.h>
#include <string.h>
#include <stdbool.h> // КРИТИЧНО: Чтобы компилятор знал тип 'bool' (ошибка на строке 933)

extern TConfigure configure;
extern volatile uint8_t lora_network_ready;
extern volatile uint8_t lora_tx_busy;
extern uint8_t init_state;
extern My_USB_State_t usb_current_state;

// Данные для пакета статуса (Кейс 4) - СТРОГО с ключевым словом extern!
extern uint8_t sending_reason;
extern bool rtc_init_result;

// Анонимная структура версий, разделенная на две extern-строки для бесконфликтной сборки
extern struct { uint8_t major; uint8_t minor; } hw_version;
extern struct { uint8_t major; uint8_t minor; } fw_version;

extern void get_model_name(char* buf);
extern uint32_t read_transmit_count(void);
extern uint8_t ConvertCh(uint8_t ch);
void LED_Impulse(uint8_t cnt);
// 2. Статические таймеры сканера портов.
// ВНИМАНИЕ: Оставьте их ТОЛЬКО ЗДЕСЬ. Со строк 666 и 1048 удалите их, чтобы не было redefinition!
/*
static uint32_t global_payload_timer = 0;
static uint32_t port_delay_timer = 0;
static uint8_t  scan_port_idx = 1;
static uint8_t  is_scan_active = 0;
*/

void LoRa_Channels_ScanAndSend(void)
{
    // Блокировка до JoinOk и завершения инициализации автомата
    if (lora_network_ready == 0 || lora_tx_busy == 1 || init_state != LORA_INIT_DONE) return;

    uint32_t now = HAL_GetTick();

    // 1. Проверяем базовый интервал отправки всей пачки
    if (!is_scan_active)
    {
        uint32_t target_interval = configure.channel[MAX_CHANNEL_NUMBER + 15].intv * 1000; // сек в мс
        if (target_interval < 5000) target_interval = 10000;

        if (now - global_payload_timer >= target_interval)
        {
            global_payload_timer = now;
            scan_port_idx = 1;
            is_scan_active = 1;
            port_delay_timer = now - 5000; // Разрешаем немедленный старт первого порта
        }
        return;
    }

    if (!LoRa_IsJoined())
    {
        lora_network_ready = 0;
        LoRa_StartSettingsSave();
        return;
    }

    // 2. ПЛАВНЫЙ ИНКРЕМЕНТ: Обрабатываем строго ПО ОДНОМУ порту раз в 5 секунд
    if (is_scan_active && (now - port_delay_timer >= 10000))
    {
        uint8_t bin_payload[256]; // Увеличенный буфер под длинный пакет
        uint32_t bin_idx = 0;
        uint8_t is_confirmed = 0;
        uint8_t has_data_for_this_port = 0;

        // Собираем данные каналов только для текущего scan_port_idx
        for (uint8_t i = 0; i < MAX_CHANNEL_NUMBER + 16; i++)
        {
            if (configure.channel[i].on == 0 || configure.channel[i].port != scan_port_idx) continue;

            int32_t current_value = 0;
            uint8_t read_success = 0;
            uint8_t is_status_packet = 0;

            // Опрос датчиков по типу
            switch (configure.channel[i].type)
            {
                case 103: // Температура I2C SHT30
                    {
                        float temp = 0.0f, hum = 0.0f;
                        if (I2C_Sensor_Read_Temperature_Humidity(&temp, &hum) == 1) {
                            current_value = (int32_t)(temp * 10.0f);
                            read_success = 1;
                        }
                    }
                    break;

                case 104: // Влажность I2C SHT30
                    {
                        float temp = 0.0f, hum = 0.0f;
                        if (I2C_Sensor_Read_Temperature_Humidity(&temp, &hum) == 1) {
                            current_value = (int32_t)(hum * 10.0f);
                            read_success = 1;
                        }
                    }
                    break;

                case 116: // Напряжение питания (батарейка)
                    {
                        uint32_t vcc = Power_Get_VCC_mV();
                        current_value = (int32_t)(vcc / 10);
                        read_success = 1;
                    }
                    break;

                case 100: // Полный статус устройства (1 в 1 из вашей прошлой прошивки)
                    {
                        // Исправлено: берем confirm и port из правильного массива configure.channel
                        is_confirmed = configure.channel[i].confirm;
                        has_data_for_this_port = 1;
                        is_status_packet = 1;

                        // 1. Записываем ID канала в начало пакета
                        bin_payload[bin_idx++] = ConvertCh(i);

                        // 2. Добавляем причину отправки (sending_reason) и сбрасываем её
                        bin_payload[bin_idx++] = sending_reason;
                        sending_reason = 1; // RECONNECT_REASON

                        // 3. Добавляем имя модели (16 байт с падингом нулями слева)
                        char model[16] = {0};
                        get_model_name(model);
                        uint32_t model_name_len = strlen(model);
                        if (model_name_len > 16) model_name_len = 16;

                        for (uint32_t zero_i = 0; zero_i < (16 - model_name_len); zero_i++) {
                            bin_payload[bin_idx++] = 0;
                        }
                        for (uint32_t char_i = 0; char_i < model_name_len; char_i++) {
                            bin_payload[bin_idx++] = (uint8_t)model[char_i];
                        }

                        // 4. Добавляем версии железа и прошивки (внутренний extern удален!)
                        bin_payload[bin_idx++] = hw_version.major;
                        bin_payload[bin_idx++] = hw_version.minor;
                        bin_payload[bin_idx++] = fw_version.major;
                        bin_payload[bin_idx++] = fw_version.minor;

                        // 5. Добавляем напряжение (1 байт)
                        uint32_t vcc_mv = Power_Get_VCC_mV();
                        bin_payload[bin_idx++] = (uint8_t)(vcc_mv / 20);

                        // 6. Добавляем статус инициализации RTC
                        bin_payload[bin_idx++] = (uint8_t)rtc_init_result;

                        // 7. Добавляем 4-байтный счетчик передач (tx_count) DWORD
                        uint32_t tx_count = read_transmit_count();
                        bin_payload[bin_idx++] = (uint8_t)((tx_count >> 24) & 0xFF);
                        bin_payload[bin_idx++] = (uint8_t)((tx_count >> 16) & 0xFF);
                        bin_payload[bin_idx++] = (uint8_t)((tx_count >> 8) & 0xFF);
                        bin_payload[bin_idx++] = (uint8_t)(tx_count & 0xFF);
                    }
                    break;
            }

            // Упаковка стандартных физических каналов (103, 104, 116), если они прочитались
            if (read_success && !is_status_packet)
            {
                is_confirmed = configure.channel[i].confirm;
                has_data_for_this_port = 1;

                // Упаковываем: [ID канала (1 байт)][Данные (2 байта)]
                bin_payload[bin_idx++] = ConvertCh(i);
                bin_payload[bin_idx++] = configure.channel[i].type;
                bin_payload[bin_idx++] = (uint8_t)((current_value >> 8) & 0xFF);
                bin_payload[bin_idx++] = (uint8_t)(current_value & 0xFF);
            }
        }

        // --- КОНЕЦ ЦИКЛА СБОРА: ОТПРАВКА В UART ---
        if (has_data_for_this_port && bin_idx > 0)
        {
            char cmd_buf[256]; // Достаточный размер для итоговой строки команды
            char hex_payload[128];

            for (uint32_t b = 0; b < bin_idx; b++) {
                sprintf(&hex_payload[b * 2], "%02X", bin_payload[b]);
            }
            hex_payload[bin_idx * 2] = '\0';

            // Исправлено: берем scan_port_idx в качестве целевого порта

			#if defined(LORA_MODULE_ACSIP_S76S)
				char* tx_type = (is_confirmed == 0) ? "ucnf" : "cnf";
				sprintf(cmd_buf, "mac tx %s %d %s", tx_type, scan_port_idx, hex_payload);
			#elif defined(LORA_MODULE_RAK811)
				sprintf(cmd_buf, "at+send=%d,%d,%s", is_confirmed, scan_port_idx, hex_payload);
			#endif

            if (usb_current_state == USB_STATE_CONNECTED) {
                //char log_buf[256];
                //sprintf(log_buf, "[Инкремент: Порт %d] Отправка HEX: %s\r\n", scan_port_idx, hex_payload);
                //USB_StartMessage(2);
                //USB_Buffer_AddRussianString(log_buf);
                //USB_Buffer_Send();
            }

            LoRa_RxBuffer_Clear();
            LED_Impulse(1);
            //lora_tx_busy = 1;
            LoRa_SendCmd(cmd_buf);
            port_delay_timer = now;
        }

        scan_port_idx++;

        if (scan_port_idx > 223) {
            is_scan_active = 0;
        }
    }
}




// === ПЕРЕМЕННЫЕ РЕЖИМА ПРОШИВКИ МОДУЛЯ (ПРОЗРАЧНЫЙ МОСТ) ===
volatile uint8_t lora_fw_update_mode = 0; // 0 - штатная работа, 1 - режим обновления модуля

#define BRIDGE_RING_SIZE 256
static uint8_t bridge_rx_ring[BRIDGE_RING_SIZE];
static volatile uint16_t bridge_head = 0;
static volatile uint16_t bridge_tail = 0;

/**
  * @brief  Включение режима обновления прошивки радиомодуля.
  *         Вызывается при получении соответствующей команды от десктопа.
  */
void LoRa_EnterFirmwareUpdateMode(void)
{
    bridge_head = 0;
    bridge_tail = 0;
    lora_fw_update_mode = 1; // Переключаем маршрутизацию прерываний на мост
}

/**
  * @brief  Вызывается из прерывания HAL_UART_RxCpltCallback в режиме моста.
  *         Кладет принятый от модуля байт в кольцо за наносекунды.
  */
void LoRa_Bridge_FeedByteFromModule(uint8_t byte)
{
    uint16_t next_head = (bridge_head + 1) % BRIDGE_RING_SIZE;
    if (next_head != bridge_tail) // Защита от переполнения
    {
        bridge_rx_ring[bridge_head] = byte;
        bridge_head = next_head;
    }
}

/**
  * @brief  Вызывается из USB CDC_Receive_FS в режиме моста.
  *         Передает порцию байт от десктопа напрямую в радиомодуль.
  */
void LoRa_Bridge_SendChunkToModule(uint8_t* data, uint32_t len)
{
    if (len > 0) {
        HAL_UART_Transmit(&huart1, data, (uint16_t)len, 500);
    }
}

/**
  * @brief  Диспетчер моста для главного цикла while(1).
  *         Выталкивает накопленные ответы модуля в USB одной пачкой.
  */
void LoRa_Bridge_Process(void)
{
    if (!lora_fw_update_mode) return;

    // Если в кольце есть данные и передатчик USB свободен
    if (bridge_head != bridge_tail && Is_USB_Busy() == 0)
    {
        uint8_t tx_chunk[64]; // Максимум 64 байта (размер одного USB Full-Speed пакета)
        uint16_t count = 0;

        // Забираем непрерывную порцию из кольца
        while (bridge_tail != bridge_head && count < sizeof(tx_chunk))
        {
            tx_chunk[count++] = bridge_rx_ring[bridge_tail];
            bridge_tail = (bridge_tail + 1) % BRIDGE_RING_SIZE;
        }

        if (count > 0) {
        	uint8_t CDC_Transmit_FS(uint8_t* Buf, uint16_t Len);
            CDC_Transmit_FS(tx_chunk, count);
        }
    }
}

/**
  * @brief  Аппаратный перевод модуля AcSiP S76S в заводской STM32 UART-загрузчик (AN3155)
  *         и включение прозрачного USB-UART моста.
  */
void LoRa_EnterHardwareBootloader(void)
{
    // 1. Настраиваем PB12 (LoRaWAN_BOOT) как выход и подаём логическую "1" (3.3 В)
    GPIO_InitTypeDef GPIO_InitStruct = {0};
    GPIO_InitStruct.Pin = GPIO_PIN_12;
    GPIO_InitStruct.Mode = GPIO_MODE_OUTPUT_PP;
    GPIO_InitStruct.Pull = GPIO_NOPULL;
    GPIO_InitStruct.Speed = GPIO_SPEED_FREQ_LOW;
    HAL_GPIO_Init(GPIOB, &GPIO_InitStruct);
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_12, GPIO_PIN_SET); // BOOT0 = 1

    HAL_Delay(20);

    // 2. Перезагружаем модуль по PB2 (LoRaWAN_Reset), удерживая BOOT0 = 1
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_2, GPIO_PIN_RESET);
    HAL_Delay(50);
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_2, GPIO_PIN_SET);
    HAL_Delay(100); // Ждем старта ROM-загрузчика STM32L073

    // 3. Перенастраиваем USART1 под требования системного загрузчика STM32:
    //    115200 бод, 8 бит данных + 1 бит чётности Even (= 9 бит в HAL), 1 стоп-бит
    HAL_NVIC_DisableIRQ(USART1_IRQn);
    HAL_UART_DeInit(&huart1);

    huart1.Init.BaudRate = 115200;
    huart1.Init.WordLength = UART_WORDLENGTH_9B; // Обязательно 9 бит при включенном Parity!
    huart1.Init.StopBits = UART_STOPBITS_1;
    huart1.Init.Parity = UART_PARITY_EVEN;       // Обязательно Even для бутлоадера STM32
    huart1.Init.Mode = UART_MODE_TX_RX;
    huart1.Init.HwFlowCtl = UART_HWCONTROL_NONE;
    HAL_UART_Init(&huart1);

    // 4. Включаем кольцевой USB-UART мост и перезапускаем приём
    LoRa_EnterFirmwareUpdateMode();

    USART1->ICR = USART_ICR_ORECF | USART_ICR_FECF | USART_ICR_NECF;
    extern uint8_t lora_rx_byte;
    HAL_UART_Receive_IT(&huart1, &lora_rx_byte, 1);
    HAL_NVIC_EnableIRQ(USART1_IRQn);
}

/**
  * @brief  Автономная проверка версии модуля при старте платы.
  *         Если версия не 1.6.5 -> переводит модуль в бутлоадер и включает режим моста.
  */
/**
  * @brief  Автономная проверка версии модуля при старте платы.
  *         - Если версия 1.6.5 -> мгновенно выходит в штатную работу.
  *         - Если версия другая или модуль молчит (стерта прошивка) ->
  *           переводит в аппаратный бутлоадер и включает мост (мигание 5 Гц).
  */
void LoRa_CheckVersionAndEnterBridge(void)
{
#if defined(LORA_MODULE_ACSIP_S76S)
    HAL_Delay(400); // Пауза на загрузку модуля после сброса

    for (uint8_t attempt = 0; attempt < 3; attempt++)
    {
        LoRa_RxBuffer_Clear();
        LoRa_SendCmd("sip get_ver");

        uint32_t start_time = HAL_GetTick();
        while (HAL_GetTick() - start_time < 500)
        {
            if (LoRa_RxBuffer_CheckReady() == 1)
            {
                char* answer = LoRa_RxBuffer_GetBuffer();

                // Если получили строку версии (содержит 'v')
                if (strstr(answer, "v") != NULL)
                {
                    if (strstr(answer, "1.6.5") != NULL)
                    {
                        // ВЕРСИЯ ПРАВИЛЬНАЯ: очищаем буфер и СРАЗУ ВЫХОДИМ из функции!
                        LoRa_RxBuffer_Clear();
                        return;
                    }
                    else
                    {
                        // ВЕРСИЯ СТАРАЯ (не 1.6.5): включаем бутлоадер, мост и мигание 5 Гц
                        LoRa_RxBuffer_Clear();
                        LoRa_EnterHardwareBootloader();
                        return;
                    }
                }
                LoRa_RxBuffer_Clear();
            }
        }
    }

    // Если все 3 попытки прошли впустую (модуль молчит или прошивка стерта) —
    // принудительно переводим его в аппаратный загрузчик и открываем мост!
    LoRa_RxBuffer_Clear();
    LoRa_EnterHardwareBootloader();
#endif
}

