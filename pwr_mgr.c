/**
  ******************************************************************************
  * @file           : pwr_mgr.c
  * @brief          : Модуль управления питанием и спящими режимами (STOP)
  ******************************************************************************
  */

#include "pwr_mgr.h"
#include "lora.h"
#include "i2c_sensor.h"
#include "leds.h"
#include "usbd_core.h"
#include "usbd_cdc.h"
#include "usb_device.h"
#include <string.h>

/* --- Внешние ссылки на структуры периферии --- */
extern RTC_HandleTypeDef hrtc;
extern UART_HandleTypeDef huart1;
extern USBD_HandleTypeDef hUsbDeviceFS;
extern My_USB_State_t usb_current_state;

/* --- Внешние прототипы системных функций --- */
void PC13_Set_As_Input(void);
void PC13_Set_As_Output_High(void);
void SystemClock_Config(void);

/* --- Глобальные переменные состояния RTC --- */
volatile uint8_t RTC_timer = 0;
volatile uint8_t RTC_wakeup = 1;
uint32_t sleep_value = 0;

/* --- Локальные буферы для работы с календарем --- */
static RTC_TimeTypeDef RTC_Time;
static RTC_DateTypeDef RTC_Date;
static RTC_AlarmTypeDef RTC_Alarm;
static uint32_t sec;

/**
  * @brief  Низкоуровневый расчет и установка будильника RTC_ALARM_B
  * @param  second: Количество секунд, через которое нужно проснуться
  */
void SetAlarmBDelay(uint32_t second)
{
    second += sleep_value;
    sleep_value = 0;

    // Считываем текущее время и дату (критично для правильной работы теневых регистров)
    HAL_RTC_GetTime(&hrtc, &RTC_Time, FORMAT_BIN);
    HAL_RTC_GetDate(&hrtc, &RTC_Date, FORMAT_BIN);

    RTC_Alarm.AlarmTime.SubSeconds = RTC_Time.SubSeconds;
    sec = (RTC_Time.Hours * 3600 + RTC_Time.Minutes * 60 + RTC_Time.Seconds + second) % 86400;

    RTC_Alarm.AlarmTime.Hours = sec / 3600;
    RTC_Alarm.AlarmTime.Minutes = (sec % 3600) / 60;
    RTC_Alarm.AlarmTime.Seconds = (sec % 3600) % 60;

    RTC_Alarm.Alarm = RTC_ALARM_B;
    RTC_Alarm.AlarmTime.TimeFormat = RTC_HOURFORMAT_24;
    RTC_Alarm.AlarmMask = RTC_ALARMMASK_DATEWEEKDAY;
    RTC_Alarm.AlarmSubSecondMask = RTC_ALARMSUBSECONDMASK_None;

    HAL_RTC_SetAlarm_IT(&hrtc, &RTC_Alarm, FORMAT_BIN);
}

/**
  * @brief  Внутренняя функция непосредственного входа в STOP режим кристалла
  * @param  wa: Флаг активации Fast WakeUp
  */
void Sleep(uint8_t wa)
{
    HAL_PWREx_EnableUltraLowPower();
    if (wa) {
        HAL_PWREx_EnableFastWakeUp();
    }

    HAL_RTCEx_DeactivateWakeUpTimer(&hrtc);
    __HAL_PWR_CLEAR_FLAG(PWR_FLAG_WU);
    __HAL_RTC_WAKEUPTIMER_CLEAR_FLAG(&hrtc, RTC_FLAG_WUTF);
    HAL_RTCEx_DeactivateWakeUpTimer(&hrtc);

    // Глушим SysTick перед самой строчкой WFI, чтобы прерывания таймера не срывали сон
    HAL_SuspendTick();

    // Принудительно очищаем EXTI линию будильника 17 и остальные линии на уровне регистров
    EXTI->PR = (1U << 17);
    EXTI->PR = 0x00FFFFFF;

    // ВХОДИМ В РЕЖИМ STOP (Кристалл засыпает)
    HAL_PWR_EnterSTOPMode(PWR_LOWPOWERREGULATOR_ON, PWR_STOPENTRY_WFI);
}

/**
  * @brief  Универсальная последовательность ухода в глубокий сон
  * @param  second: Время сна в секундах
  */

void RTC_Sleep(uint32_t second)
{
#if defined(LORA_MODULE_ACSIP_S76S)
    // 1. Отправляем команду глубокого сна (попробуйте сначала с uart_on, если останется 8 мА — замените на uart_off)
    LoRa_RxBuffer_Clear();
    LoRa_SendCmd("sip sleep 604800 uart_off");
    HAL_Delay(200);

    // Если модуль ответил Invalid (не успел закрыть RX2) -> сброс и повторный сон
    if (strstr(LoRa_RxBuffer_GetBuffer(), "Invalid") != NULL)
    {
        LoRa_Reset();
        HAL_Delay(500);
        LoRa_RxBuffer_Clear();
        LoRa_SendCmd("sip sleep 604800 uart_off");
        HAL_Delay(200);
        extern volatile uint8_t lora_network_ready;
        lora_network_ready = 0;
    }
#elif defined(LORA_MODULE_RAK811)
    LoRa_SendCmd("at+sleep");
    HAL_Delay(200);
#endif

    // 2. UART1 НЕ отключаем! Только запрещаем прерывание на время сна, чтобы случайный шум не разбудил МК
    HAL_NVIC_DisableIRQ(USART1_IRQn);

    // 3. Гасим АЦП и его внутренний ИОН (VREFINT)
    extern ADC_HandleTypeDef hadc;
    ADC->CCR &= ~(ADC_CCR_VREFEN | ADC_CCR_TSEN);
    HAL_ADC_DeInit(&hadc);
    __HAL_RCC_HSI_DISABLE();

    // 4. Консервируем датчики, светодиоды и пин контроля USB
    I2C_Sensor_DeInit();
    LEDs_Prepare_For_Sleep();
    PC13_Set_As_Input();

    // 5. Взводим будильник и очищаем отложенные прерывания, чтобы STOP гарантированно сработал
    SetAlarmBDelay(second);
    HAL_SuspendTick();
    EXTI->PR = 0xFFFFFFFF;
    NVIC->ICPR[0] = 0xFFFFFFFF;
    __HAL_PWR_CLEAR_FLAG(PWR_FLAG_WU);

    Sleep(1);

    // ===================================================================
    //       ТОЧКА ПРОСЫПАНИЯ ПО БУДИЛЬНИКУ ALARM B
    // ===================================================================
    SystemClock_Config();
    HAL_ResumeTick();

    // Перезапускаем прерывание приема UART1
    USART1->ICR = USART_ICR_ORECF | USART_ICR_FECF | USART_ICR_NECF;
    huart1.RxState = HAL_UART_STATE_READY;
    huart1.Lock = HAL_UNLOCKED;
    extern uint8_t lora_rx_byte;
    HAL_UART_Receive_IT(&huart1, &lora_rx_byte, 1);
    HAL_NVIC_EnableIRQ(USART1_IRQn);

    // Перезапускаем остальную периферию
    Power_Wakeup_Init();
#if defined(LORA_MODULE_ACSIP_S76S)
    // Для пробуждения по UART команда сна выше должна быть с uart_on (не uart_off)
    LoRa_SendCmd("sip get_ver");
    HAL_Delay(50);
#elif defined(LORA_MODULE_RAK811)
    LoRa_SendCmd("");
    HAL_Delay(50);
#endif
}

/**
  * @brief  Аналог функции RTC_Sleep (для совместимости со старыми вызовами)
  */
void Power_Enter_Deep_Sleep(uint32_t timeout_seconds)
{
    RTC_Sleep(timeout_seconds);
}

/**
  * @brief  Восстановление и "холодный" рестарт периферии после выхода из режима STOP
  */
void Power_Wakeup_Init(void)
{
    // 1. Восстанавливаем основную тактовую частоту ядра (32 МГц) и SysTick
    SystemClock_Config();
    HAL_ResumeTick();

    // 2. Гасим внутренний WakeUp таймер, если он взвелся
    HAL_RTCEx_DeactivateWakeUpTimer(&hrtc);

    // 3. Восстанавливаем ножки светодиодов и шину I2C2 для датчика SHT30
    LEDs_Wakeup();
    extern void MX_I2C2_Init(void);
    MX_I2C2_Init();
    extern void MX_ADC_Init(void);
    MX_ADC_Init();

    // 4. === ПОЛНЫЙ ХОЛОДНЫЙ СТАРТ USB ===
    // Проверяем физическое наличие кабеля в разъеме
    if (HAL_GPIO_ReadPin(USB_EN_GPIO_Port, USB_EN_Pin) == GPIO_PIN_SET)
    {
        // 1. Включаем опорный буфер и генератор 48 МГц (HSI48) для USB
        __HAL_RCC_SYSCFG_CLK_ENABLE();
        SYSCFG->CFGR3 |= SYSCFG_CFGR3_ENREF_HSI48;
        RCC->CRRCR |= RCC_CRRCR_HSI48ON;
        uint32_t hsi_wait = HAL_GetTick();
        while (((RCC->CRRCR & RCC_CRRCR_HSI48RDY) == 0) &&
               (HAL_GetTick() - hsi_wait < 50))
        {
        }

        // 2. Включаем тактирование USB и выводим трансивер из Power Down
        __HAL_RCC_USB_CLK_ENABLE();
        USB->CNTR &= ~USB_CNTR_PDWN;
        HAL_Delay(1);
        USB->CNTR = 0;
        USB->ISTR = 0;

        // 3. Переподключаем линию D+ через PC13
        PC13_Set_As_Input();
        HAL_Delay(50);
        PC13_Set_As_Output_High();
        HAL_Delay(100);

        // 4. Запускаем стек USB CDC с чистого листа
        extern void MX_USB_DEVICE_Init(void);
        MX_USB_DEVICE_Init();

        extern USBD_HandleTypeDef hUsbDeviceFS;
        USBD_CDC_HandleTypeDef *hcdc = (USBD_CDC_HandleTypeDef*)hUsbDeviceFS.pClassData;
        if (hcdc != NULL) {
            hcdc->TxState = 0;
        }

        usb_current_state = USB_STATE_CONNECTED;
    }
    else
    {
        PC13_Set_As_Input();
        usb_current_state = USB_STATE_DISCONNECTED;
    }


    // 5. Очищаем буфер ответов LoRa и проверяем статус связи
    LoRa_RxBuffer_Clear();
    //LoRa_CheckConnection();
}

/**
  * @brief  Официальный коллбэк обработки прерывания Будильника B
  */
void HAL_RTCEx_AlarmBEventCallback(RTC_HandleTypeDef *hrtc)
{
    HAL_RTC_DeactivateAlarm(hrtc, RTC_ALARM_B);
    RTC_timer = 0;
    RTC_wakeup = 1;
}
