import React from "react";
import { Flex, Switch, Typography } from "antd";

const { Text } = Typography;

export interface SettingToggleRowProps {
  title: React.ReactNode;
  description: React.ReactNode;
  checked: boolean;
  onChange: (checked: boolean) => void;
}

export function SettingToggleRow({ title, description, checked, onChange }: SettingToggleRowProps) {
  return (
    <Flex justify="space-between" align="center" gap={16}>
      <div>
        <div style={{ fontWeight: 500 }}>{title}</div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          {description}
        </Text>
      </div>
      <Switch checked={checked} onChange={onChange} />
    </Flex>
  );
}
